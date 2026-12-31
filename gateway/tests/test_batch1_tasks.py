from __future__ import annotations

import json
import re
from pathlib import Path

from guides import guides

REPO_ROOT = Path(__file__).resolve().parents[2]
RIGS_DIR = REPO_ROOT / "gateway" / "data" / "rigs"
PORTRAIT_JS = REPO_ROOT / "gateway" / "static" / "portrait.js"
WEAR_VIEW_KT = (
    REPO_ROOT
    / "wear-app"
    / "app"
    / "src"
    / "main"
    / "java"
    / "com"
    / "watchbot"
    / "wear"
    / "avatar"
    / "LayeredMeshAvatarView.kt"
)


def _mouth_render_defaults() -> tuple[dict[str, float], dict[str, float]]:
    """Parse default mouth physics from the Watch renderer (Kotlin) and the Web Rig Studio (JS)."""
    kt_text = WEAR_VIEW_KT.read_text(encoding="utf-8")
    js_text = PORTRAIT_JS.read_text(encoding="utf-8")
    num = r"([0-9.]+)"
    kt_names = {
        "mouth_fade_floor": "mouthFadeFloor",
        "mouth_fade_gain": "mouthFadeGain",
        "dizzy_mouth_alpha": "dizzyMouthAlpha",
        "o_mouth_scale": "oMouthScale",
        "o_mouth_offset_y": "oMouthOffsetY",
    }
    kt: dict[str, float] = {}
    for key, name in kt_names.items():
        field = re.search(rf"val {name}: Float = {num}f", kt_text)
        parsed = re.search(rf'optDouble\("{key}", {num}\)\?\.toFloat\(\) \?: {num}f', kt_text)
        assert field and parsed, f"missing Kotlin default for {key}"
        # Data-class default, JSON fallback and null fallback must agree
        assert float(field[1]) == float(parsed[1]) == float(parsed[2]), key
        kt[key] = float(field[1])
    js = {
        key: float(m[1])
        for key in kt_names
        if (m := re.search(rf"p\.{key} \?\? {num}", js_text))
    }
    return kt, js


def test_am4_resting_mouth_never_shows_beside_open_mouth():
    """A-M4: on every rig, the painted resting mouth is hidden while a procedural mouth is drawn over it.

    Reverting the fade for the other rigs brought back a visible resting-mouth line on both sides of the
    open mouth, so full fade is now the shared default; only the O-mouth shape stays per character.
    """
    kt, js = _mouth_render_defaults()
    # Web preview has no dizzy state; everything it does define must match the watch
    assert set(js) == set(kt) - {"dizzy_mouth_alpha"}
    assert all(js[key] == kt[key] for key in js)

    rig_paths = sorted(RIGS_DIR.glob("*/rig.json"))
    assert not RIGS_DIR.is_dir() or {p.parent.name for p in rig_paths} >= {  # the public repository has none
        "claude", "deepseek", "gemini", "glm", "gpt", "grok", "qianwen",
    }
    for rig_path in rig_paths:
        char_id = rig_path.parent.name
        physics = json.loads(rig_path.read_text(encoding="utf-8")).get("physics", {})
        phys = {**kt, **{k: v for k, v in physics.items() if k in kt}}
        # Wavy dizzy mouth is drawn on top, so the resting mouth must be gone
        assert phys["dizzy_mouth_alpha"] == 0.0, char_id
        if physics.get("overlay_mouth", True) is False:
            continue  # e.g. grok stretches its painted mouth instead of drawing an overlay
        # 0.10 = barely speaking, 0.34 = excited, 0.50 = surprised O-mouth
        for mouth in (0.10, 0.34, 0.50, 1.0):
            alpha = max(phys["mouth_fade_floor"], min(1.0, 1.0 - mouth * phys["mouth_fade_gain"]))
            assert alpha <= 0.005, f"{char_id}: resting mouth still visible at mouth={mouth} (alpha={alpha:.2f})"

    # O-mouth size/offset are for single characters; these keep the original shape
    assert (kt["o_mouth_scale"], kt["o_mouth_offset_y"]) == (1.0, 0.0)
    for char_id in ("claude", "deepseek", "gemini", "glm", "gpt", "grok", "qianwen"):
        rig = RIGS_DIR / char_id / "rig.json"
        physics = json.loads(rig.read_text(encoding="utf-8")).get("physics", {}) if RIGS_DIR.is_dir() else {}
        assert {"o_mouth_scale", "o_mouth_offset_y"}.isdisjoint(physics), char_id

    # D-5 & A-M4 recheck: dizzy branch must precede speaking branch,
    # while grok (overlay_mouth=false) keeps its mouth when speaking while dizzy.
    kt_text = WEAR_VIEW_KT.read_text(encoding="utf-8")
    dizzy_branch = 'role == "mouth" && isDizzy && (mouth <= 0.06f || phys.overlayMouth)'
    speak_branch = 'role == "mouth" && phys.overlayMouth && mouth > 0.06f'
    assert dizzy_branch in kt_text
    assert speak_branch in kt_text
    assert kt_text.index(dizzy_branch) < kt_text.index(speak_branch)


def test_d1_rig_manager_import_pngs_denoises_and_autocrops(tmp_path):
    """D-1: RigManager.import_pngs removes alpha<16 dust and tiny corner speckles before cropping."""
    import io
    import numpy as np
    from PIL import Image
    from app.rig_manager import RigManager, clean_and_crop_layer

    arr = np.zeros((512, 512, 4), dtype=np.uint8)
    # Real content: 120x120 block in center
    arr[200:320, 200:320] = [240, 210, 200, 255]
    # Corner speckles (1-4 px) and faint alpha<16 dust that used to force full-canvas size
    arr[0, 0] = [100, 100, 100, 255]
    arr[510:512, 510:512] = [100, 100, 100, 255]
    arr[50, 50] = [200, 200, 200, 12]

    buf = io.BytesIO()
    Image.fromarray(arr, mode="RGBA").save(buf, format="PNG")

    mgr = RigManager(base_dir=tmp_path)
    rig = mgr.import_pngs("test_avatar", [("01_face.png", buf.getvalue())])
    assert len(rig["layers"]) == 1
    lay = rig["layers"][0]
    out_im = Image.open(tmp_path / "test_avatar" / lay["file"]).convert("RGBA")
    assert out_im.size == (120, 120)
    assert abs(lay["x"] - 200 / 512) < 0.002
    assert abs(lay["y"] - 200 / 512) < 0.002

    # Ensure small legitimate facial feature layers (e.g. two small eyebrows) are preserved
    brows = np.zeros((256, 256, 4), dtype=np.uint8)
    brows[80:86, 60:80] = [80, 50, 40, 255]
    brows[80:86, 176:196] = [80, 50, 40, 255]
    res = clean_and_crop_layer(Image.fromarray(brows, mode="RGBA"))
    assert res is not None
    cropped_brows, bbox = res
    assert bbox == (60, 80, 196, 86)
    assert cropped_brows.size == (136, 6)


def test_am1_linux_pairing_script_hardening():
    """A-M1: Linux pairing script pins full commit (--from), writes token via stdin (700/600), and cleans state dir."""
    script = (REPO_ROOT / "scripts" / "muse-pair-linux.sh").read_text(encoding="utf-8")
    full_sha = "5e011153dca517d7f75ac530ab868f083f38880d"
    # Pinned full commit for both install.sh AND the installed package (--from)
    assert "/main/linux/install.sh" not in script
    assert full_sha in script
    assert 'MUSE_SDK_SOURCE="git+https://github.com/facebookincubator/muse-gadget-sdk@${MUSE_SDK_COMMIT}#subdirectory=linux"' in script
    assert 'bash "$TMP_INSTALL" --from "$MUSE_SDK_SOURCE"' in script
    # First install NEVER passes --sdk-token on CLI (pre-writes 0700 dir / 0600 file via stdin instead)
    assert 'bash "$TMP_INSTALL" --sdk-token' not in script
    assert 'sudo install -d -m 700 "$STATE_DIR"' in script
    assert 'printf \'%s\\n\' "$SDK_TOKEN" | sudo tee "${STATE_DIR}/sdk_token" >/dev/null' in script
    assert 'sudo chmod 600 "${STATE_DIR}/sdk_token"' in script
    assert script.index('sudo install -d -m 700 "$STATE_DIR"') < script.index('bash "$TMP_INSTALL"')
    # Interactive hidden prompt & env var export (not argv to python3)
    assert "read -r -s -p" in script
    assert 'MUSE_SDK_TOKEN="$SDK_TOKEN" sudo --preserve-env=MUSE_SDK_TOKEN python3' in script
    # Cleans up /var/lib/musegadget credentials after export
    assert 'sudo rm -f "${STATE_DIR}/pairing.json" "${STATE_DIR}/identity.json" "${STATE_DIR}/sdk_token"' in script
    # Reminds user to delete temporary bundle file after import
    assert "delete ${OUTPUT_PATH} right away" in script


def test_am3_cryptography_and_certifi_declared_explicitly():
    """A-M3: cryptography and certifi are direct dependencies in requirements.txt and pinned in requirements.lock."""
    req_lines = [
        line.strip().lower()
        for line in (REPO_ROOT / "gateway" / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert any(line.startswith("cryptography") for line in req_lines)
    assert any(line.startswith("certifi") for line in req_lines)

    lock_lines = [
        line.strip().lower()
        for line in (REPO_ROOT / "gateway" / "requirements.lock").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert any(line.startswith("cryptography==") for line in lock_lines)
    assert any(line.startswith("certifi==") for line in lock_lines)


def test_am2_am6_am8_muse_docs_and_notice():
    """A-M2, A-M6, A-M8: Muse unpair prompt, README caveat, and vendored upstream commit in NOTICE."""
    words = (REPO_ROOT / "gateway" / "static" / "console" / "lang" / "zh-TW.js").read_text(encoding="utf-8")
    for when in ("undoText", "undone"):  # before and after
        assert re.search(rf"^\s*{when}: .*Muse App 的 Settings → Devices 移除此裝置", words, re.M), when

    readme = guides()
    assert "Meta Muse" in readme
    assert "並非正式受支援的產品" in readme
    assert "Muse App → Settings → Devices" in readme

    notice = (REPO_ROOT / "gateway" / "app" / "muse_sdk" / "NOTICE").read_text(encoding="utf-8")
    assert "Vendored from facebookincubator/muse-gadget-sdk@5e01115 (2026-12-14)" in notice
    changed = re.findall(r"- (\S+\.py)\s+\(modified", notice)  # the Apache licence wants every changed file to say so itself
    assert len(changed) == 5 and all("# Modified by WatchBot" in (REPO_ROOT / "gateway/app/muse_sdk" / name).read_text(encoding="utf-8")[:1200] for name in changed)


def test_b2_gitignore_keeps_secrets_and_data_out():
    """B-2: keys, conversations and databases can never be committed."""
    import shutil
    import subprocess

    if not (REPO_ROOT / ".git").exists() or not shutil.which("git"):
        return

    must_ignore = [
        "gateway/data/runtime_config.json",
        "gateway/data/model_profiles.json",
        "gateway/data/history.json",
        "gateway/data/history_deepseek.json",
        "gateway/data/memory.db",
        "gateway/data/affection.db",
        "gateway/data/usage.db",
        "gateway/data/muse/pairing.json",
        "gateway/data/muse/identity.json",
        "gateway/data/muse/sdk_token",
        "gateway/.env",
        "random_clip.wav",
    ]
    for rel in must_ignore:
        res = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "check-ignore", "-q", rel],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"{rel} MUST stay gitignored"


def test_d2_d3_watch_async_decode_and_zero_per_frame_allocations():
    """D-2 & D-3: Watch avatar decodes PNGs on background executor and caches blush shader/emotion/layers."""
    kt = WEAR_VIEW_KT.read_text(encoding="utf-8")
    host_kt = (WEAR_VIEW_KT.parent / "HybridAvatarHost.kt").read_text(encoding="utf-8")

    # D-2: background single-thread executor + generation guard + A->B->A cancellation + no cold-start procedural flash
    assert "Executors.newSingleThreadExecutor" in kt
    assert "fun loadRigForAsync(" in kt
    assert "fun loadRigFor(" not in kt
    assert "private var decodingAvatarId: String? = null" in kt
    assert "if (decodingAvatarId != null && decodingAvatarId != safeId)" in kt
    assert "loadGeneration.incrementAndGet()" in kt
    assert "mainHandler.post" in kt
    assert "decodeExecutor.shutdownNow()" in kt
    assert "meshView.loadRigForAsync(" in host_kt
    assert "meshView.release()" in host_kt
    # Cold start with an available rig keeps proceduralView GONE instead of flashing it
    cold_start_block = host_kt[host_kt.index("if (!meshView.hasLoadedRig())"):host_kt.index("meshView.loadRigForAsync")]
    assert "proceduralView.visibility = View.GONE" in cold_start_block
    assert "applyActiveRenderer(useMesh = false)" not in cold_start_block

    # D-3: cached blush RadialGradient with setLocalMatrix, cached emotionLowerName, cached LoadedRig fields
    assert "getOrCreateBlushShader" in kt
    assert "shader.setLocalMatrix(blushMatrix)" in kt
    assert "emotionLowerName" in kt
    assert "val hasCustomHappyEyes: Boolean" in kt
    assert "val eyewhiteLayer: RigLayer?" in kt
    # No per-frame RadialGradient / emotion.name.lowercase() / intArrayOf(-1, 1) inside draw methods
    draw_section = kt[kt.index("override fun onDraw"):]
    assert "emotion.name.lowercase()" not in draw_section
    assert "intArrayOf(-1, 1)" not in draw_section
    assert "floatArrayOf(-0.35f, 0f, 0.35f)" not in draw_section
    assert "rig.layers.any" not in draw_section
    assert "rig.layers.firstOrNull" not in draw_section


def test_c1_auth_status_reports_token_configured():
    """C-1: /api/auth/status distinguishes unconfigured server from configured access token."""
    from fastapi.testclient import TestClient
    from app.config import RuntimeConfigUpdate
    from app.main import create_app

    app = create_app()
    with TestClient(app) as client:
        # Ensure token is unconfigured
        cfg_mgr = app.state.config_mgr
        cfg_mgr.update(RuntimeConfigUpdate(watchbot_access_token=""))

        # Simulate non-local (LAN / proxied) request when token is not configured
        res_unconf = client.get(
            "/api/auth/status",
            headers={"host": "192.0.2.10:18765", "x-forwarded-for": "192.0.2.50"},
        )
        assert res_unconf.status_code == 200
        body = res_unconf.json()
        assert body["auth_required"] is True
        assert body["authenticated"] is False
        assert body["token_configured"] is False

        # Once a token is configured, token_configured becomes True
        cfg_mgr.update(RuntimeConfigUpdate(watchbot_access_token="test-c1-token-123456"))
        res_conf = client.get(
            "/api/auth/status",
            headers={"host": "192.0.2.10:18765"},
        )
        assert res_conf.status_code == 200
        body2 = res_conf.json()
        assert body2["auth_required"] is True
        assert body2["authenticated"] is False
        assert body2["token_configured"] is True

        # Authenticated with Bearer token
        res_ok = client.get(
            "/api/auth/status",
            headers={"authorization": "Bearer test-c1-token-123456"},
        )
        assert res_ok.status_code == 200
        body3 = res_ok.json()
        assert body3["authenticated"] is True
        assert body3["token_configured"] is True

    # Frontend setup guide & README docs exist
    words = (REPO_ROOT / "gateway" / "static" / "console" / "lang" / "zh-TW.js").read_text(encoding="utf-8")
    readme = guides()
    ways = words.split("    ways: [", 1)[1].split("\n    ]", 1)[0]
    assert "http://localhost:" in ways and "/api/auth/generate-token" in ways
    assert "ssh -L 18765:127.0.0.1:18765" in readme
    assert "忘記金鑰" in readme


def test_c2_telemetry_disabled_excludes_hr_and_steps_from_prompt():
    """C-2: When telemetry_enabled=False, heart rate and steps are excluded from LLM system prompt."""
    from app.config import GatewaySettings
    from app.profiles import ProfileManager, build_effective_system_prompt
    from app.watch_telemetry import WatchTelemetryTracker

    defaults = GatewaySettings()
    assert defaults.telemetry_enabled is False  # only after it has been turned on (B-5)
    assert defaults.telemetry_proactive_enabled is True

    tracker = WatchTelemetryTracker()
    tracker.update(heart_rate=122, steps=9123, battery=84, device="Watch8")

    # Enabled: telemetry appears in prompt
    on_block, _ = tracker.consume_for_turn(enabled=True, proactive_enabled=True, user_text="我現在心跳幾下")
    assert "122bpm" in on_block
    assert "9,123步" in on_block

    # Disabled: both consume_for_turn and build_readonly_block return empty strings
    off_block, off_badge = tracker.consume_for_turn(enabled=False, proactive_enabled=True, user_text="我現在心跳幾下")
    assert off_block == ""
    assert off_badge is None
    assert tracker.build_readonly_block(enabled=False) == ""

    # Full effective system prompt must not contain HR or steps when disabled
    prof = ProfileManager().active_profile
    prompt_off = build_effective_system_prompt(prof, telemetry_block=off_block)
    assert "122bpm" not in prompt_off
    assert "9,123步" not in prompt_off
    assert "手錶唯讀感測器參考" not in prompt_off

    # UI toggle privacy notice and README privacy section exist
    words = (REPO_ROOT / "gateway" / "static" / "console" / "lang" / "zh-TW.js").read_text(encoding="utf-8")
    readme = guides()
    assert "資料會傳送至目前使用的 AI 服務" in words
    assert "隱私與資料流向說明" in readme







