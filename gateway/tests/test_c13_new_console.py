"""The console (C-13, C-14): what the server gives it. The pages themselves are tested in tests/ui/."""
from __future__ import annotations

import ast
import asyncio
import io
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import main as main_mod
from app.context import AppContext
from app.main import create_app
from app.rig_manager import RigManager

STATIC = Path(main_mod.__file__).resolve().parent.parent / "static"
CONSOLE = STATIC / "console"


def test_page_opens_without_a_key_but_its_data_does_not(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WATCHBOT_ACCESS_TOKEN", "a-token")
    client = TestClient(create_app())
    page = client.get("/")
    assert page.status_code == 200 and "no-store" in page.headers["cache-control"]
    assert "/static/console/main.js" in page.text
    redir = client.get("/new", follow_redirects=False)
    assert redir.status_code == 302 and redir.headers["location"] == "/" and "no-store" in redir.headers["cache-control"]
    assert client.get("/static/console/main.js").status_code == 200
    for path in ("/api/memories", "/api/mcp/servers", "/api/rigs/qianwen/face.webp", "/new/anything", "/old"):
        assert client.get(path).status_code == 401, path


def test_pwa_manifest_and_icons() -> None:
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert '<link rel="manifest" href="/static/manifest.json"' in html
    assert '<link rel="apple-touch-icon" href="/static/icon-192.png"' in html
    assert 'name="theme-color" content="#121116"' in html
    assert 'viewport-fit=cover' in html
    manifest = json.loads((STATIC / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["start_url"] == "/"
    assert manifest["theme_color"] == "#121116"
    assert manifest["background_color"] == "#1d1c23"


def test_updated_files_are_used_at_once_and_fonts_are_kept() -> None:
    client = TestClient(create_app())
    cache = lambda path: client.get(path).headers["cache-control"]
    for path in ("console/main.js", "console/css/base.css", "rig.js", "rig.css"):
        assert cache(f"/static/{path}") == "no-cache", path
    font = next((STATIC / "vendor" / "fonts").rglob("*.woff2")).relative_to(STATIC).as_posix()
    assert "immutable" in cache(f"/static/{font}")
    again = client.get("/static/console/main.js", headers={"If-None-Match": client.get("/static/console/main.js").headers["etag"]})
    assert again.status_code == 304


def test_every_file_the_page_asks_for_exists() -> None:
    mentions = {
        ".html": r"""(?:src|href)="(/static/[^"#?]+)""",
        ".js": r"""(?:\bfrom|\bimport|\bnew URL)\s*\(?\s*["'](\.[^"']+)["']""",
        ".css": r"""url\(["']?(?!data:)([^"')]+)""",
    }
    checked, missing = 0, []
    for path in [STATIC / "index.html", STATIC / "vendor" / "fonts" / "fonts.css", *CONSOLE.rglob("*.js"), *CONSOLE.rglob("*.css")]:
        for name in re.findall(mentions[path.suffix], path.read_text(encoding="utf-8")):
            checked += 1
            target = STATIC / name.removeprefix("/static/") if name.startswith("/static/") else path.parent / name
            if not target.is_file():
                missing.append(f"{path.name}: {name}")
    assert missing == [] and checked > 150


def test_words_are_only_in_the_language_file() -> None:
    """Adding a language must not mean searching through the pages."""
    for path in CONSOLE.rglob("*.js"):
        if path.parent.name == "lang":
            continue
        code = re.sub(r"^\s*//.*$|\s//\s.*$|/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.M | re.S)
        assert not re.findall(r"[\u3000-\u30ff\u4e00-\u9fff\uff00-\uffef]+", code), path.name


def test_words_are_written_the_way_software_writes_them() -> None:
    """The table is in AGENTS.md. What a character says is not a word of the console, so the sentences to try a voice with are left out."""
    everyday = r"不對|連不上|沒辦法|拿掉|還沒|怎麼|打開|接口|推薦|夥伴|現在|修改|沒有成功|不用|自己|她"
    for path in (CONSOLE / "lang" / "zh-TW.js", STATIC / "rig.html", STATIC / "rig.js", STATIC / "rig-list.js"):
        code = re.sub(r"sayDefault: \{.*?\}|^\s*//.*$|<!--.*?-->", "", path.read_text(encoding="utf-8"), flags=re.M | re.S)
        found = [text for text in re.findall(r'"[^"\n]*"|`[^`]*`|>[^<>]+<', code) if re.search(everyday, text)]
        assert not found, f"{path.name}: {found}"


def test_what_the_gateway_says_is_written_the_same_way() -> None:
    """The reasons that the pages and the watch show as they are."""
    everyday = r"不能|不對|連不上|沒辦法|拿掉|還沒|怎麼|打開|接口|推薦|夥伴|現在|換成|別的|不可為空|為空白?$|控制在|重置|本地"
    said = {"error", "reason", "message", "detail"}
    found = []
    for path in (STATIC.parent / "app").rglob("*.py"):
        if "muse_sdk" in path.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            words = []
            if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
                words = [*node.exc.args, *(k.value for k in node.exc.keywords)]
            elif isinstance(node, ast.Dict):
                words = [v for k, v in zip(node.keys, node.values) if isinstance(k, ast.Constant) and k.value in said]
            elif isinstance(node, ast.Call) and getattr(node.func, "attr", "") in ("on_error", "on_subtitle"):
                words = node.args
            for word in words:
                text = "".join(n.value for n in ast.walk(word) if isinstance(n, ast.Constant) and isinstance(n.value, str))
                if re.search(everyday, text):
                    found.append(f"{path.name}:{node.lineno}: {text}")
    assert found == []


# ---------------- The conversation ----------------


def test_welcome_brings_the_newest_message_of_everyone() -> None:
    app = create_app()
    for who, role, text in (("qianwen", "user", "第一句"), ("qianwen", "assistant", "第二句"), ("gemini", "user", "對別人說的")):
        asyncio.run(app.state.hub.add_message(role, text, profile_id=who))
    client = TestClient(app)
    with client.websocket_connect("/ws/monitor") as console:
        last = console.receive_json()["last_messages"]
    assert {who: message["text"] for who, message in last.items()} == {"qianwen": "第二句", "gemini": "對別人說的"}
    with client.websocket_connect("/ws/watch") as watch:
        assert "last_messages" not in watch.receive_json()


def test_end_of_speech_says_how_long_the_watch_goes_on() -> None:
    class Socket:
        def __init__(self) -> None:
            self.sent: list = []

        async def send_json(self, message: dict) -> None:
            self.sent.append(message)

        async def send_bytes(self, data: bytes) -> None:
            self.sent.append(len(data))

    async def speak() -> tuple[list, list]:
        ctx = AppContext()
        watch, console = Socket(), Socket()
        ctx.hub._monitors.add(console)
        turn = ctx.make_callbacks(watch, is_watch=True)
        await turn.on_audio_start(24000)
        for _ in range(4):
            await turn.on_audio_chunk(bytes(24000))  # half a second each, sent at once
        await turn.on_audio_end()
        return watch.sent, console.sent

    watch, console = asyncio.run(speak())
    assert watch[1:5] == [24000] * 4 and len(console) == 2  # the sound itself goes to the watch alone
    assert watch[-1] == console[-1] and console[-1]["type"] == "audio_end"
    assert 1.7 < console[-1]["remaining"] <= 2


def test_drawings_are_downloaded_once(tmp_path: Path) -> None:
    app = create_app()
    app.state.rig_mgr._dir = tmp_path
    _rig(tmp_path)
    client = TestClient(app)
    address = "/api/rigs/someone/assets/head.png"
    assert client.get(f"{address}?v=1").headers["cache-control"] == "private, max-age=86400"  # a new version has a new address
    assert "cache-control" not in client.get(address).headers


# ---------------- Face pictures ----------------


def _rig(tmp_path: Path, **changes) -> RigManager:
    """A 400 px canvas: green head in the middle, a hidden red layer and a red layer for one emotion on top of it."""
    folder = tmp_path / "someone"
    folder.mkdir(exist_ok=True)
    for name, colour in {"head": (0, 160, 0, 255), "hidden": (255, 0, 0, 255), "angry": (255, 0, 0, 255)}.items():
        Image.new("RGBA", (200, 200), colour).save(folder / f"{name}.png")
    place = {"x": 0.25, "y": 0.25, "w": 0.5, "h": 0.5}
    rig = {
        "avatar_id": "someone",
        "version": 1,
        "canvas_w": 400,
        "canvas_h": 400,
        "anchors": {"face_box": [0.35, 0.35, 0.3, 0.3]},
        "layers": [
            {"id": "head", "file": "head.png", **place},
            {"id": "hidden", "file": "hidden.png", "visible": False, **place},
            {"id": "angry", "file": "angry.png", "emotion_only": "angry", **place},
        ],
        **changes,
    }
    (folder / "rig.json").write_text(json.dumps(rig), encoding="utf-8")
    return RigManager(tmp_path)


def _colour(data: bytes) -> tuple[int, ...]:
    with Image.open(io.BytesIO(data)) as img:
        assert img.format == "WEBP" and img.width == img.height <= 192
        return img.convert("RGBA").getpixel((img.width // 2, img.height // 2))


def test_face_picture_shows_only_what_is_normally_visible(tmp_path: Path) -> None:
    rigs = _rig(tmp_path)
    data = rigs.face_webp("someone")
    r, g, b, a = _colour(data)
    assert g > 120 and r < 40 and b < 40 and a == 255
    assert rigs.face_webp("someone") is data  # drawn once

    # a changed rig is drawn again
    _rig(tmp_path, version=2, layers=[{"id": "angry", "file": "angry.png", "x": 0.25, "y": 0.25, "w": 0.5, "h": 0.5}])
    r, g, _, _ = _colour(rigs.face_webp("someone"))
    assert r > 200 and g < 60


def test_a_face_drawn_without_its_forehead_is_not_larger_than_the_others(tmp_path: Path) -> None:
    """哈基米: under her hair the face ends early. Measured by its height, the picture came closer than those of the others (C-74)."""
    faces = []
    for name, box in {"whole": [0.4, 0.3, 0.2, 0.23], "covered": [0.4, 0.38, 0.2, 0.15]}.items():  # the same chin
        (tmp_path / name).mkdir()
        faces.append(_rig(tmp_path / name, anchors={"face_box": box}).face_webp("someone"))
    assert faces[0] == faces[1]


def test_no_face_picture_is_not_an_error(tmp_path: Path) -> None:
    rigs = _rig(tmp_path, anchors={})
    assert rigs.face_webp("someone") is None and rigs.face_webp("nobody") is None and rigs.face_webp("../../etc") is None

    app = create_app()
    client = TestClient(app)
    app.state.rig_mgr._dir = tmp_path
    _rig(tmp_path)
    assert client.get("/api/rigs/someone/face.webp").status_code == 200
    _rig(tmp_path, version=3)
    (tmp_path / "someone" / "head.png").write_bytes(b"not a picture")
    assert client.get("/api/rigs/someone/face.webp").status_code == 404
    assert client.get("/api/rigs/nobody/face.webp").status_code == 404


# ---------------- Stage 3: Local CPU voice detection & remote voice list ----------------


def test_local_cpu_voice_detection_and_voices_r5_scoping(monkeypatch: pytest.MonkeyPatch) -> None:
    """GET /api/voice-service/local-cpu detects voice-cpu; POST /api/voice-service/voices enforces R5 key scoping."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    seen_auth: list[str | None] = []

    class _FakeCpu(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            return

        def do_GET(self) -> None:
            seen_auth.append(self.headers.get("Authorization"))
            if self.path == "/health":
                body = json.dumps({
                    "ok": True,
                    "service": "watchbot-voice-cpu",
                    "version": "0.1.0",
                    "kokoro_variant": "fp16",
                    "default_voices": {"zh": "zf_001", "ja": "jf_alpha"},
                    "installed": {"asr": True, "zh": True, "ja": False},
                    "components": {
                        "asr": {"id": "asr", "name": "SenseVoice", "installed": True, "download_mb": 163.0, "license": "FunASR Model License"},
                        "zh": {"id": "zh", "name": "Kokoro ZH", "installed": True, "download_mb": 217.3, "license": "Apache-2.0"},
                    },
                }).encode("utf-8")
            elif self.path == "/v1/voices":
                body = json.dumps({
                    "default_voices": {"zh": "zf_001", "ja": "jf_alpha"},
                    "by_language": {"zh": ["zf_001", "zf_002"], "ja": ["jf_alpha"]},
                    "voices": [
                        {"id": "zf_001", "language": "zh", "gender": "female", "model": "kokoro-v1.1-zh"},
                        {"id": "zf_002", "language": "zh", "gender": "female", "model": "kokoro-v1.1-zh"},
                        {"id": "jf_alpha", "language": "ja", "gender": "female", "model": "kokoro-v1.0"},
                    ],
                }).encode("utf-8")
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _FakeCpu)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    try:
        # 1) Found when WATCHBOT_VOICE_CPU_URLS points to running fake voice-cpu
        monkeypatch.setenv("WATCHBOT_VOICE_CPU_URLS", f"http://127.0.0.1:{port}")
        app = create_app()
        client = TestClient(app)
        det = client.get("/api/voice-service/local-cpu").json()
        assert det["found"] is True
        assert det["base_url"] == f"http://127.0.0.1:{port}/v1"
        assert det["components"]["zh"]["installed"] is True
        assert det["by_language"]["zh"] == ["zf_001", "zf_002"]

        # 2) Not found when pointed at closed port
        monkeypatch.setenv("WATCHBOT_VOICE_CPU_URLS", "http://127.0.0.1:1")
        miss = client.get("/api/voice-service/local-cpu").json()
        assert miss["found"] is False

        # 3) /api/voice-service/voices reuses stored key ONLY on matching origin (R5)
        assert client.post("/api/config", json={
            "shared_voice_provider": "openai_audio",
            "shared_voice_asr_base_url": f"http://127.0.0.1:{port}/v1",
            "shared_voice_asr_api_key": "same-origin-secret",
        }).status_code == 200
        seen_auth.clear()
        v_same = client.post("/api/voice-service/voices", json={"base_url": f"http://127.0.0.1:{port}/v1", "api_key": "***"}).json()
        assert v_same["ok"] is True and len(v_same["voices"]) == 3
        assert seen_auth == ["Bearer same-origin-secret"]

        # Changing stored origin to another host must NOT leak stored key to port!
        assert client.post("/api/config", json={
            "shared_voice_asr_base_url": "http://10.0.0.50:9999/v1",
            "shared_voice_asr_api_key": "other-host-secret",
        }).status_code == 200
        seen_auth.clear()
        v_diff = client.post("/api/voice-service/voices", json={"base_url": f"http://127.0.0.1:{port}/v1", "api_key": "***"}).json()
        assert v_diff["ok"] is True
        assert seen_auth == [None]

        # 4) A model with a voice service of its own: its key, never the shared one, and only for its own server
        def heard(**request) -> list[str | None]:
            seen_auth.clear()
            assert client.post("/api/voice-service/voices", json=request).json()["ok"] is True
            return list(seen_auth)

        here = f"http://127.0.0.1:{port}/v1"
        client.post("/api/config", json={"shared_voice_asr_base_url": here, "shared_voice_asr_api_key": "shared-secret"})
        client.post("/api/model-profiles", json={"id": "own", "name": "own", "voice_pipeline": "openai_audio", "voice_base_url": here, "voice_api_key": "own-secret"})
        client.post("/api/model-profiles", json={"id": "away", "name": "away", "voice_pipeline": "openai_audio", "voice_base_url": "http://10.0.0.50:9999/v1", "voice_api_key": "away-secret"})
        assert heard(model_profile_id="own") == ["Bearer own-secret"]
        assert heard(model_profile_id="away", base_url=here) == [None]
        assert heard(model_profile_id="own", api_key="typed") == ["Bearer typed"]
        assert client.post("/api/voice-service/voices", json={"model_profile_id": "nobody"}).status_code == 404
        # 5) An address that was emptied in the form means the usual one, and not the stored one
        for body in ({"model_profile_id": "own"}, {"target": "primary"}):
            seen_auth.clear()
            assert client.post("/api/voice-service/voices", json={**body, "base_url": "", "api_key": "for-openai"}).json()["ok"] is False
            assert seen_auth == []
        # 6) A key only for speaking, with one address for both
        client.post("/api/model-profiles", json={"id": "one-server", "name": "x", "voice_pipeline": "openai_audio", "voice_base_url": here, "voice_tts_api_key": "tts-only"})
        assert heard(model_profile_id="one-server") == ["Bearer tts-only"]
        assert heard(model_profile_id="one-server", base_url=here) == ["Bearer tts-only"]
        # 7) Listening and speaking at two computers: the voices are those of the second, which does not get the key of the first
        client.post("/api/model-profiles", json={"id": "two-servers", "name": "y", "voice_pipeline": "openai_audio", "voice_base_url": "http://10.0.0.50:9999/v1", "voice_api_key": "away-secret", "voice_tts_base_url": here})
        assert heard(model_profile_id="two-servers") == [None]
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------- Stage 4: Voice reference audio download ----------------


def test_voice_ref_audio_get_endpoint_auth_and_404(monkeypatch: pytest.MonkeyPatch) -> None:
    """GET /api/voice-profiles/{id}/ref-audio?lang= returns stored ref audio (no-store), 404 when absent, 401 without auth."""
    from app.protocol import pcm16_to_wav_bytes

    wav_zh = pcm16_to_wav_bytes(b"\x01\x00" * 600, sample_rate=24000)
    wav_ja = pcm16_to_wav_bytes(b"\x02\x00" * 600, sample_rate=24000)

    app = create_app()
    client = TestClient(app)
    created = client.post("/api/voice-profiles", json={"id": "aud_v", "name": "試聽聲線"})
    assert created.status_code == 200

    assert client.get("/api/voice-profiles/missing/ref-audio").status_code == 404
    assert client.get("/api/voice-profiles/aud_v/ref-audio?lang=zh").status_code == 404
    assert client.get("/api/voice-profiles/aud_v/ref-audio?lang=ja").status_code == 404

    assert client.post(
        "/api/voice-profiles/aud_v/ref-audio?lang=zh",
        files={"file": ("zh.wav", wav_zh, "audio/wav")},
    ).status_code == 200
    assert client.post(
        "/api/voice-profiles/aud_v/ref-audio?lang=ja",
        files={"file": ("ja.wav", wav_ja, "audio/wav")},
    ).status_code == 200

    r_zh = client.get("/api/voice-profiles/aud_v/ref-audio?lang=zh")
    assert r_zh.status_code == 200
    assert r_zh.content == wav_zh
    assert "audio/wav" in r_zh.headers["content-type"]
    assert "no-store" in r_zh.headers["cache-control"]

    r_ja = client.get("/api/voice-profiles/aud_v/ref-audio?lang=ja")
    assert r_ja.status_code == 200 and r_ja.content == wav_ja

    # Protected when access token is configured
    monkeypatch.setenv("WATCHBOT_ACCESS_TOKEN", "a-token")
    authed_client = TestClient(create_app())
    assert authed_client.get("/api/voice-profiles/aud_v/ref-audio").status_code == 401


def test_character_name_mark_and_color_are_checked_when_changed() -> None:
    """The color goes into style sheets and to the watch. A new character was checked, a changed one was not."""
    client = TestClient(create_app())
    before = client.get("/api/profiles").json()["profiles"][0]
    url = f"/api/profiles/{before['id']}"
    for bad in ({"name": "   "}, {"theme_color": "red"}, {"theme_color": "#abc"}, {"theme_color": "#3b82f6;background:url(//x)"}, {"theme_color": ""}):
        r = client.post(url, json={**bad, "purr_style": "cat"})
        assert r.status_code == 400, bad
        assert r.json()["detail"]
    assert client.get("/api/profiles").json()["profiles"][0] == before  # refused as a whole
    assert client.post("/api/profiles", json={"name": "小月", "theme_color": "url(//x)"}).status_code == 400
    assert client.post("/api/profiles/nobody", json={"name": ""}).status_code == 404

    now = client.post(url, json={"name": "  " + "長" * 30, "badge": "一二三四五六", "ja_name_kana": "ア" * 40, "theme_color": " #A1B2C3 "}).json()
    assert (now["name"], now["badge"], now["ja_name_kana"], now["theme_color"]) == ("長" * 20, "一二三四", "ア" * 24, "#a1b2c3")
    assert client.post(url, json={"badge": " ", "ja_name_kana": ""}).json()["badge"] == "✨"


def test_the_key_of_the_built_in_gemini_can_be_removed() -> None:
    """It is also kept in the general settings, for memories and other Gemini models, and came back from there."""
    def gemini(client: TestClient, mid: str = "gemini") -> dict:
        return next(m for m in client.get("/api/model-profiles").json()["model_profiles"] if m["id"] == mid)

    app = create_app()
    client = TestClient(app)
    client.post("/api/model-profiles", json={"id": "second", "name": "second", "llm_provider": "gemini"})
    assert not gemini(client, "second")["llm_api_key_set"]
    client.post("/api/model-profiles/gemini", json={"llm_api_key": "a-key", "llm_model": "gemini-test"})
    assert [gemini(client)[k] for k in ("llm_api_key_set", "llm_api_key_borrowed")] == [True, False]
    assert [gemini(client, "second")[k] for k in ("llm_api_key_set", "llm_api_key_borrowed")] == [True, True]
    client.post("/api/model-profiles/gemini", json={"llm_api_key": "***", "llm_context_turns": 9})  # the original console sends this for "no change"
    client.post("/api/model-profiles/gemini", json={"name": "Gemini"})
    assert app.state.config_mgr.settings.gemini_api_key == "a-key"
    client.post("/api/model-profiles/second", json={"llm_api_key": ""})
    assert gemini(client)["llm_api_key_set"]

    client.post("/api/model-profiles/gemini", json={"llm_api_key": ""})
    for c in (client, TestClient(create_app())):  # and it stays away after a restart
        assert not gemini(c)["llm_api_key_set"] and not gemini(c, "second")["llm_api_key_set"]


def test_the_shared_gemini_key_stays_when_the_model_only_changes_its_service() -> None:
    client = TestClient(create_app())
    key_set = lambda mid: next(m for m in client.get("/api/model-profiles").json()["model_profiles"] if m["id"] == mid)["llm_api_key_set"]
    client.post("/api/model-profiles", json={"id": "second", "name": "second", "llm_provider": "gemini"})
    client.post("/api/model-profiles/gemini", json={"llm_api_key": "a-key", "llm_model": "gemini-test"})
    client.post("/api/model-profiles/gemini", json={"llm_provider": "openai_compat", "llm_preset": "deepseek", "llm_base_url": "https://api.deepseek.com/v1", "llm_api_key": ""})
    assert (key_set("gemini"), key_set("second")) == (False, True)
    client.post("/api/model-profiles/gemini", json={"llm_provider": "gemini", "llm_base_url": "", "llm_api_key": ""})  # the page sends no key along with another service
    assert (key_set("gemini"), key_set("second")) == (True, True)
    client.post("/api/model-profiles/gemini", json={"llm_api_key": ""})  # but this is somebody who clears it
    assert (key_set("gemini"), key_set("second")) == (False, False)


def test_a_typed_key_never_goes_to_the_address_of_another_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """The list of models is asked for while the form shows a service that is not saved yet and has no address."""
    asked: list[tuple[str, str, str]] = []

    async def fake(**kw) -> dict:
        asked.append((kw["provider"], kw["base_url"], kw["api_key"]))
        return {"ok": True, "models": []}

    monkeypatch.setattr("app.routes.models.discover_provider_models", fake)
    client = TestClient(create_app())
    client.post("/api/config", json={"omlx_base_url": "http://mac:8000/v1"})
    client.post("/api/model-profiles", json={"id": "ds", "name": "ds", "llm_model": "ds-test", "llm_api_key": "sk-deepseek", "voice_pipeline": "custom_omlx", "voice_base_url": "http://other-mac:8000/v1", "voice_api_key": "mac-key"})

    def ask(**body) -> tuple[str, str, str]:
        assert client.post("/api/model-profiles/ds/models", json=body).status_code == 200
        return asked.pop()

    deepseek, own_mac, openai = "https://api.deepseek.com/v1", "http://other-mac:8000/v1", "https://api.openai.com/v1"
    # What is stored: its address and its key
    assert ask(provider="openai_compat", preset="deepseek") == ("openai_compat", deepseek, "sk-deepseek")
    assert ask() == ("openai_compat", deepseek, "sk-deepseek")
    assert ask(provider="openai_compat", preset="deepseek", api_key="new") == ("openai_compat", deepseek, "new")
    assert ask(target="voice", provider="omlx", voice_pipeline="custom_omlx") == ("omlx", own_mac, "mac-key")
    assert ask(target="voice", provider="omlx") == ("omlx", own_mac, "mac-key")
    # Another service: neither the address nor the key
    assert ask(provider="anthropic", preset="custom", api_key="sk-ant") == ("anthropic", "https://api.anthropic.com", "sk-ant")
    assert ask(provider="openai_compat", preset="custom", api_key="k") == ("openai_compat", "", "k")
    assert ask(provider="omlx", preset="custom") == ("omlx", "http://mac:8000/v1", "")
    assert ask(provider="gemini", preset="custom") == ("gemini", "", "")
    for target in ("voice", "voice_tts"):
        assert ask(target=target, provider="openai_compat", voice_pipeline="openai_audio", api_key="sk-openai") == ("openai_compat", openai, "sk-openai")
        assert ask(target=target, provider="openai_compat", voice_pipeline="vllm_omni", api_key="k") == ("openai_compat", "", "k")
    out = client.post("/api/voice-service/voices", json={"model_profile_id": "ds", "voice_pipeline": "openai_audio", "api_key": "sk-openai"}).json()
    assert out["ok"] is False and "網址" in out["error"]


def test_the_key_of_the_shared_mac_does_not_follow_a_model_to_another_one() -> None:
    client = TestClient(create_app())
    new = lambda mid, **body: client.post("/api/model-profiles", json={"id": mid, "name": mid, "voice_pipeline": "custom_omlx", "voice_api_key": "mac-key", **body}).json()["model_profile"]
    assert not new("n")["voice_api_key_set"]  # no address: the shared oMLX, which has its own key (C-69)
    assert new("m", voice_base_url="http://mac:8000/v1")["voice_api_key_set"]
    save = lambda **body: client.post("/api/model-profiles/m", json=body).json()["model_profile"]["voice_api_key_set"]
    assert save(asr_model="another-model") and save(voice_base_url="http://mac:8000/v1/")
    assert not save(voice_base_url="http://other-mac:8000/v1")
    assert save(voice_api_key="new")
    assert save(voice_base_url="http://other-mac:8000/v1/")
    assert not save(voice_base_url="")


def test_an_emptied_address_does_not_bring_back_the_stored_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """The box says which address is used when it is empty. A new key for that one must not go to the stored one."""
    asked: list[tuple[str, str, str]] = []

    async def fake(**kw) -> dict:
        asked.append((kw["provider"], kw["base_url"], kw["api_key"]))
        return {"ok": True, "models": []}

    monkeypatch.setattr("app.routes.models.discover_provider_models", fake)
    client = TestClient(create_app())
    client.post("/api/config", json={"omlx_base_url": "http://mac:8000/v1"})

    def ask(mid: str, **body) -> tuple[str, str, str]:
        assert client.post(f"/api/model-profiles/{mid}/models", json=body).status_code == 200
        return asked.pop()

    def add(mid: str, **body) -> None:
        if body.get("llm_api_key") and not body.get("llm_model"):
            body["llm_model"] = "test-model"
        assert client.post("/api/model-profiles", json={"id": mid, "name": mid, **body}).status_code == 200

    claude, openai = "https://api.anthropic.com", "https://api.openai.com/v1"
    add("proxy", llm_provider="anthropic", llm_base_url="http://proxy:1/v1", llm_api_key="old")
    assert ask("proxy", provider="anthropic", base_url="", api_key="sk-official") == ("anthropic", claude, "sk-official")
    assert ask("proxy", provider="anthropic", base_url="") == ("anthropic", claude, "")
    add("official", llm_provider="anthropic", llm_base_url=claude, llm_api_key="mine")
    assert ask("official", provider="anthropic", base_url="") == ("anthropic", claude, "mine")  # the same place
    add("own", llm_preset="custom", llm_base_url="http://host-a:1/v1", llm_api_key="old")
    assert ask("own", provider="openai_compat", preset="custom", base_url="", api_key="new") == ("openai_compat", "", "new")
    # Shown as DeepSeek because of its address, though the preset says "custom": moving to 其他相容 looks the same to the Gateway
    add("ds", llm_preset="custom", llm_base_url="https://api.deepseek.com/v1", llm_api_key="sk-ds")
    assert ask("ds", provider="openai_compat", preset="custom", base_url="", api_key="new") == ("openai_compat", "", "new")
    assert ask("ds", provider="openai_compat", preset="custom", base_url="") == ("openai_compat", "", "")

    add("mac", voice_pipeline="custom_omlx", voice_base_url="http://other-mac:8000/v1", voice_api_key="old")
    assert ask("mac", target="voice", provider="omlx", voice_pipeline="custom_omlx", base_url="", api_key="typed") == ("omlx", "http://mac:8000/v1", "")  # the shared one has its own key (C-69)
    assert ask("mac", target="voice", provider="omlx", voice_pipeline="custom_omlx", base_url="") == ("omlx", "http://mac:8000/v1", "")
    for pipeline, usual in (("openai_audio", openai), ("vllm_omni", "")):
        add(pipeline, voice_pipeline=pipeline, voice_base_url="http://host-a:1/v1", voice_api_key="old", voice_tts_base_url="http://host-b:1/v1", voice_tts_api_key="old-tts")
        for target in ("voice", "voice_tts"):
            body = {"target": target, "provider": "openai_compat", "voice_pipeline": pipeline, "base_url": ""}
            assert ask(pipeline, **body, api_key="new") == ("openai_compat", usual, "new")
            assert ask(pipeline, **body) == ("openai_compat", usual, "")

    # One address, and a key only for speaking: the same key as when it really speaks
    add("tts", voice_pipeline="openai_audio", voice_base_url="http://host-a:1/v1", voice_tts_api_key="tts-only")
    assert ask("tts", target="voice_tts", provider="openai_compat", voice_pipeline="openai_audio", base_url="http://host-a:1/v1") == ("openai_compat", "http://host-a:1/v1", "tts-only")
    assert ask("tts", target="voice_tts", provider="openai_compat", voice_pipeline="openai_audio", base_url="http://host-b:1/v1") == ("openai_compat", "http://host-b:1/v1", "")


def test_the_management_key_does_not_outlive_xai() -> None:
    client = TestClient(create_app())
    client.post("/api/model-profiles", json={"id": "x", "name": "x", "llm_preset": "xai", "llm_base_url": "https://api.x.ai/v1", "billing_api_key": "xai-mgmt", "billing_team_id": "team"})

    def save(**body) -> tuple[bool, str]:
        now = client.post("/api/model-profiles/x", json=body).json()["model_profile"]
        return now["billing_api_key_set"], now["billing_team_id"]

    assert save(llm_model="grok-5", billing_api_key="***") == (True, "team")
    assert save(llm_preset="deepseek", llm_base_url="https://api.deepseek.com/v1", llm_api_key="") == (False, "")
    assert save(llm_preset="xai", llm_base_url="https://api.x.ai/v1", billing_api_key="new", billing_team_id="t2") == (True, "t2")
