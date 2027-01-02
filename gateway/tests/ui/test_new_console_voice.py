"""Browser tests for Settings -> 語音 (C-13 stage 3, C-11 items 4 & 5, E-9 backup voice)."""
from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

expect = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed", exc_type=ImportError).expect


def _start_fake_voice_cpu():
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            return

        def _json(self, obj: object, code: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if key := self.headers.get("Authorization"):
                self.server.keys.append(key)
            if self.path == "/health":
                self._json({
                    "ok": True,
                    "service": "watchbot-voice-cpu",
                    "version": "0.1.0",
                    "kokoro_variant": "fp16",
                    "default_voices": {"zh": "zf_001", "ja": "jf_alpha"},
                    "installed": {"asr": True, "zh": True, "ja": True},
                    "components": {
                        "asr": {"id": "asr", "name": "SenseVoice int8", "installed": True, "download_mb": 163.0, "license": "FunASR Model License"},
                        "zh": {"id": "zh", "name": "Kokoro v1.1-zh", "installed": True, "download_mb": 217.3, "license": "Apache-2.0"},
                        "ja": {"id": "ja", "name": "Kokoro v1.0", "installed": True, "download_mb": 192.0, "license": "Apache-2.0"},
                    },
                })
                return
            if self.path in ("/v1/voices", "/v1/audio/voices"):
                self._json({
                    "default_voices": {"zh": "zf_001", "ja": "jf_alpha"},
                    "by_language": {"zh": ["zf_001", "zf_002", "zf_009"], "ja": ["jf_alpha", "jf_nezumi"]},
                    "voices": [
                        {"id": "zf_001", "language": "zh", "gender": "female", "model": "kokoro-v1.1-zh"},
                        {"id": "zf_002", "language": "zh", "gender": "female", "model": "kokoro-v1.1-zh"},
                        {"id": "zf_009", "language": "zh", "gender": "female", "model": "kokoro-v1.1-zh"},
                        {"id": "jf_alpha", "language": "ja", "gender": "female", "model": "kokoro-v1.0"},
                        {"id": "jf_nezumi", "language": "ja", "gender": "female", "model": "kokoro-v1.0"},
                    ],
                })
                return
            self._json({"error": "not found"}, 404)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    srv.keys = []  # what it was sent
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


def test_the_services_can_be_chosen_although_a_request_fails(server, open_page) -> None:
    """They come with the first message. The page asked for them once more, and had none to choose from when that failed."""
    page = open_page(server, "settings/voice", allow=("ERR_FAILED",), first=lambda page: page.route("**/api/voice-providers", lambda route: route.abort()))
    services = page.locator("section.group").filter(has=page.get_by_role("heading", name="共用語音服務")).get_by_label(re.compile("服務類型"))
    expect(services.locator("option")).to_have_count(len(server.api("/api/voice-providers")["providers"]) + 2)  # and the one on this computer, and none
    expect(services).to_have_value("omlx")


def test_voice_providers_switch_impact_test_unsaved_and_backup(server, open_page, ai) -> None:
    page = open_page(server, "settings/voice")
    expect(page.get_by_role("heading", name="語音", exact=True)).to_be_visible()

    primary_card = page.locator("section.group").filter(has=page.get_by_role("heading", name="共用語音服務"))
    backup_card = page.locator("section.group").filter(has=page.get_by_role("heading", name="備用語音服務"))
    primary_sel = primary_card.get_by_label(re.compile("服務類型"))
    backup_sel = backup_card.get_by_label(re.compile("服務類型"))

    # Switch primary to vLLM-Omni -> shows separate ASR & TTS fields. What it can do is not listed: that stood above the result of the test, as if it was a part of it
    primary_sel.select_option("vllm_omni")
    expect(primary_card.get_by_text("聲音複製・")).to_have_count(0)
    expect(primary_card.get_by_text("不支援聲音複製")).to_have_count(0)
    expect(primary_card.get_by_label("聲音複製模型（Base）")).to_be_visible()

    # Switch primary to openai_audio -> blank URL is OpenAI official: shows 還沒選模型 & deprecation notice;
    # once a self-hosted URL (ai.url) is entered, both warnings disappear and self-hosted defaults apply!
    primary_sel.select_option("openai_audio")
    expect(primary_card.get_by_text("不支援聲音複製")).to_be_visible()
    expect(primary_card.get_by_text("OpenAI 語音合成將於 2027/1/6 停用，whisper-1 將於 2027/2/26 停用，請改用其他服務。")).to_be_visible()
    expect(primary_card.get_by_text("尚未選擇模型")).to_have_count(2)
    primary_card.get_by_label("辨識伺服器網址").fill(ai.url)
    expect(primary_card.get_by_text("OpenAI 語音合成將於 2027/1/6 停用")).to_have_count(0)
    expect(primary_card.get_by_text("尚未選擇模型")).to_have_count(0)
    primary_card.get_by_label("辨識 API Key（選填）").fill("sk-primary-test")

    # Test BEFORE saving: hits FakeAI using unsaved form values!
    primary_card.get_by_role("button", name="測試").click()
    expect(primary_card.get_by_role("status")).to_contain_text(f"辨識結果「{ai.heard}」")
    assert server.api("/api/config")["shared_voice_provider"] == "omlx"  # not saved yet!

    # Click Save -> switch-impact dialog lists characters whose voices will change; Cancel keeps unsaved draft!
    sent: list[dict] = []
    page.on("request", lambda r: r.method == "POST" and r.url.endswith("/api/config") and sent.append(r.post_data_json))
    primary_card.get_by_role("button", name="儲存").click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("千問")
    dialog.get_by_role("button", name="取消").click()
    assert sent == []
    expect(primary_card.get_by_text("有未儲存的變更")).to_be_visible()

    # Confirm switch -> saves ONLY changed fields, clears password input, shows Clear button
    primary_card.get_by_role("button", name="儲存").click()
    page.get_by_role("dialog").get_by_role("button", name="繼續").click()
    expect(primary_card.get_by_text("有未儲存的變更")).to_be_hidden()
    expect(primary_card.get_by_label("辨識 API Key（選填）")).to_have_value("")
    expect(primary_card.get_by_label("辨識 API Key（選填）")).to_have_attribute("placeholder", "已儲存")
    assert sent == [{
        "shared_voice_provider": "openai_audio",
        "shared_voice_asr_base_url": ai.url,
        "shared_voice_asr_api_key": "sk-primary-test",
    }]

    # Configure backup voice service & test unsaved via ?target=backup
    backup_sel.select_option("openai_audio")
    backup_card.get_by_label("辨識伺服器網址").fill(ai.url)
    backup_card.get_by_role("button", name="測試").click()
    expect(backup_card.get_by_role("status")).to_contain_text(f"辨識結果「{ai.heard}」")
    backup_card.get_by_role("button", name="儲存").click()
    expect(backup_card.get_by_text("有未儲存的變更")).to_be_hidden()
    cfg_now = server.api("/api/config")
    assert cfg_now["backup_voice_provider"] == "openai_audio"
    assert cfg_now["backup_voice_asr_base_url"] == ai.url


def test_local_cpu_detection_first_time_setup_and_voice_picker(make_server, open_page) -> None:
    # 1) When local voice-cpu is NOT running, shows download plan, sizes, licenses, and commands (never runs install!)
    srv_off = make_server(WATCHBOT_VOICE_CPU_URLS="http://127.0.0.1:1")
    srv_off.api("/api/config", {"shared_voice_provider": "none", "memory_embedding_provider": "none", "memory_auto_extract": False})
    page_off = open_page(srv_off, "settings/voice")

    # C-11 item 5: First-time setup card with 3 choices appears when no voice service is configured
    expect(page_off.get_by_role("heading", name="尚未設定語音服務")).to_be_visible()
    page_off.get_by_role("button", name=re.compile("Gateway 主機（CPU）")).click()
    expect(page_off.get_by_text("Gateway 主機上找不到語音服務")).to_be_visible()
    expect(page_off.get_by_text("730 MB")).to_be_visible()
    expect(page_off.get_by_text("FunASR Model License")).to_be_visible()
    expect(page_off.locator(".cpu-box code").first).to_be_visible()

    # 2) When voice-cpu IS running, auto-detects, fills primary or backup as openai_audio, and VoicePick lists /v1/voices!
    cpu_srv, cpu_port = _start_fake_voice_cpu()
    try:
        srv_on = make_server(WATCHBOT_VOICE_CPU_URLS=f"http://127.0.0.1:{cpu_port}")
        srv_on.api("/api/config", {"shared_voice_provider": "none", "memory_embedding_provider": "none", "memory_auto_extract": False})
        page = open_page(srv_on, "settings/voice")
        page.get_by_role("button", name=re.compile("Gateway 主機（CPU）")).click()
        expect(page.get_by_text(f"http://127.0.0.1:{cpu_port}/v1")).to_be_visible()
        expect(page.get_by_text("Kokoro v1.1-zh")).to_be_visible()

        # Apply as backup -> fills backup card as openai_audio (NOT a new provider kind!)
        page.get_by_role("button", name=re.compile("設為備用語音")).click()
        backup_card = page.locator("section.group").filter(has=page.get_by_role("heading", name="備用語音服務"))
        expect(backup_card.get_by_label(re.compile("服務類型"))).to_have_value("openai_audio")
        expect(backup_card.get_by_label("辨識伺服器網址")).to_have_value(f"http://127.0.0.1:{cpu_port}/v1")
        expect(backup_card.get_by_label("合成伺服器網址")).to_have_value(f"http://127.0.0.1:{cpu_port}/v1")

        # Open voice list picker from /v1/voices and pick zf_002
        backup_card.get_by_role("button", name="選擇").last.click()
        dialog = page.get_by_role("dialog")
        expect(dialog.get_by_role("heading", name="中文")).to_be_visible()
        expect(dialog.get_by_role("heading", name="日語")).to_be_visible()
        dialog.get_by_role("button", name="zf_002").click()
        expect(backup_card.get_by_label("預設聲音名稱")).to_have_value("zf_002")

        backup_card.get_by_role("button", name="儲存").click()
        expect(backup_card.get_by_text("有未儲存的變更")).to_be_hidden()
        saved = srv_on.api("/api/config")
        assert saved["backup_voice_provider"] == "openai_audio"
        assert saved["backup_voice_tts_voice"] == "zf_002"
    finally:
        cpu_srv.shutdown()
        cpu_srv.server_close()


@pytest.mark.parametrize("typed", [("辨識 API Key（選填）",), ("辨識 API Key（選填）", "合成 API Key（選填）")])
def test_a_key_typed_for_openai_does_not_go_to_the_cpu_voice(make_server, open_page, typed: tuple[str, ...]) -> None:
    """The addresses are filled in by the page, so no field is left (C-69)."""
    cpu, port = _start_fake_voice_cpu()
    try:
        server = make_server(WATCHBOT_VOICE_CPU_URLS=f"http://127.0.0.1:{port}")
        server.api("/api/config", {"shared_voice_provider": "openai_audio", "memory_embedding_provider": "none", "memory_auto_extract": False})
        page = open_page(server, "settings/voice")
        card = page.locator("section.group").filter(has=page.get_by_role("heading", name="共用語音服務"))
        for label in typed:
            card.get_by_label(label).fill("sk-for-openai")
        card.get_by_label(re.compile("服務類型")).select_option("local_cpu")
        page.get_by_role("button", name=re.compile("設為主要語音|設為共用語音")).click()
        expect(card.get_by_label("辨識伺服器網址")).to_have_value(f"http://127.0.0.1:{port}/v1")
        card.get_by_role("button", name="選擇").last.click()
        page.get_by_role("dialog").get_by_role("button", name="zf_002").click()
        assert cpu.keys == []
        for label in typed:
            expect(card.get_by_label(label)).to_have_value("")
    finally:
        cpu.shutdown()
        cpu.server_close()


def test_the_parts_of_the_cpu_voice_are_named_in_the_language_of_the_console(make_server, open_page) -> None:
    """C-67. The service names them in Chinese, and this is what the English guide tells people without a Mac to install."""
    page = open_page(make_server(UI_LANGUAGE="en", SHARED_VOICE_PROVIDER="none"), "home")
    parts = {"asr": ("SenseVoice（語音辨識，int8 ONNX）", 163.0), "zh": ("Kokoro v1.1-zh（中文語音合成，fp16）", 217.3), "ja": ("Kokoro v1.0（日文語音合成，fp16）", 191.7)}
    components = {i: {"id": i, "name": name, "installed": True, "download_mb": mb, "license": "Apache-2.0"} for i, (name, mb) in parts.items()}
    found = {"found": True, "base_url": "http://voice-cpu:18766/v1", "installed": dict.fromkeys(parts, True), "default_voices": {"en": "af_heart"}, "components": components}
    page.route("**/api/voice-service/local-cpu", lambda route: route.fulfill(json=found))
    page.goto(page.url.replace("#home", "#settings/voice"))
    page.get_by_role("button", name=re.compile("The Gateway’s host")).click()
    expect(page.locator(".cpu-item b")).to_have_text(["Speech recognition", "Chinese synthesis", "Japanese and English synthesis"])
    expect(page.locator(".cpu-item .sub").nth(2)).to_have_text("Kokoro v1.0 · 191.7 MB · Apache-2.0")
    assert not re.search("[\u3040-\u30ff\u4e00-\u9fff]", page.locator(".cpu-box").inner_text())


@pytest.mark.parametrize(("installer", "commands", "says"), [
    ("windows", [r"powershell -ExecutionPolicy Bypass -File .\voice-cpu\install.ps1"], "完成後重新啟動 Gateway"),
    ("linux", ["cd voice-cpu && ./install.sh"], "執行此指令，完成後點選「重新偵測」"),
    ("docker", ["docker compose --profile voice-cpu up -d"], "下載完成後點選「重新偵測」"),
    ("", ["cd voice-cpu && ./install.sh", r"powershell -ExecutionPolicy Bypass -File .\voice-cpu\install.ps1", "docker compose --profile voice-cpu up -d"], "執行其中一個指令"),
])
def test_only_the_command_for_this_computer_is_shown(make_server, open_page, installer: str, commands: list[str], says: str) -> None:
    """C-83. It showed the ones for Linux and for Docker on every computer, and neither works on Windows without Docker."""
    page = open_page(make_server(SHARED_VOICE_PROVIDER="none"), "home")
    page.route("**/api/voice-service/local-cpu", lambda route: route.fulfill(json={"found": False, "installer": installer, "installed": {}, "components": {}}))
    page.goto(page.url.replace("#home", "#settings/voice"))
    page.get_by_role("button", name=re.compile("Gateway 主機")).click()
    expect(page.locator(".cpu-box code")).to_have_text(commands)
    expect(page.locator(".cpu-box")).to_contain_text(says)


def test_backup_on_another_mac_shows_which_models_it_uses(server, open_page) -> None:
    page = open_page(server, "settings/voice", "laptop")
    backup = page.locator("section.group").filter(has=page.get_by_role("heading", name="備用語音服務"))
    backup.get_by_label(re.compile("服務類型")).select_option("omlx")
    usual = server.api("/api/config")
    listening, cloning = backup.get_by_label("辨識模型名稱"), backup.get_by_label("聲音複製模型（Base）")
    expect(listening).to_have_value("")  # empty means the same as the main service, and the page says which that is
    expect(listening).to_have_attribute("placeholder", usual["omlx_stt_model"])
    expect(cloning).to_have_attribute("placeholder", usual["omlx_tts_base_model"])

    # names of models differ only at the end, so it is the end that has to be in view
    main = page.get_by_label("聲音複製模型（Base）").first
    end_in_view = "el => getComputedStyle(el).direction === 'rtl' && el.scrollLeft === 0"
    assert main.evaluate("el => el.scrollWidth > el.clientWidth"), "this test needs a name that does not fit"
    assert main.evaluate(end_in_view)
    main.focus()  # to type in it, it is an ordinary field again
    assert not main.evaluate(end_in_view)

    # from right to left, a sign or a number at either end of a name would be shown at the other end: "models/x/"
    dialog = open_page(server, "settings/model/qwen")
    dialog.get_by_role("button", name="新增模型").click()
    new = dialog.locator("#m-new-model")
    new.fill("very-long-organization/huggingface-cache/Qwen3-Embedding-0.6B-8bit")
    new.blur()
    assert new.evaluate("el => el.scrollWidth > el.clientWidth") and new.evaluate(end_in_view)
    for name, turned in (("/models/Qwen3", False), ("@cf/baai/bge", False), ("org/model:", False), ("(beta) org/model", False), ("01-ai/Yi-34B", False), ("Qwen/Qwen3-ASR-1.7B:8bit", True), ("千問/模型", True)):
        for field in (main, listening, new):
            field.fill(name)
            field.blur()
            assert field.evaluate("el => getComputedStyle(el).direction") == ("rtl" if turned else "ltr"), name


def test_stability_sliders_cantonese_and_live_voice_status(server, open_page, ai) -> None:
    page = open_page(server, "settings/voice")
    sent: list[dict] = []
    page.on("request", lambda r: r.method == "POST" and r.url.endswith("/api/config") and sent.append(r.post_data_json))

    # 1) Stability presets save immediately; custom expands 5 sliders and saves on release
    page.get_by_role("radio", name=re.compile("生動")).click()
    expect(page.get_by_role("radio", name=re.compile("生動"))).to_have_attribute("aria-checked", "true")
    page.get_by_role("radio", name=re.compile("自訂")).click()
    temp_slider = page.get_by_label("溫度")
    expect(temp_slider).to_be_visible()
    # Dragging (input only) updates display without saving; releasing (change via fill) saves once
    temp_slider.evaluate("el => { el.value = '0.75'; el.dispatchEvent(new Event('input', { bubbles: true })); }")
    page.wait_for_timeout(120)
    assert len(sent) == 1
    temp_slider.fill("0.7")
    page.wait_for_timeout(150)

    # 3) Avoid Cantonese switch saves immediately
    page.get_by_role("switch", name="避免粵語發音").click()
    expect(page.get_by_role("switch", name="避免粵語發音")).to_have_attribute("aria-checked", "false")

    assert sent == [
        {
            "omlx_tts_temperature": 0.8,
            "omlx_tts_top_k": 50,
            "omlx_tts_top_p": 0.92,
            "omlx_tts_repetition_penalty": 1.05,
            "omlx_tts_min_chunk_chars": 8,
        },
        {"omlx_tts_temperature": 0.7},
        {"dual_track_opencc": False},
    ]

    # 4) Live store.voice status updates when primary fails over to backup
    status_card = page.locator("section.group").filter(has=page.get_by_role("heading", name="語音狀態"))
    expect(status_card).to_contain_text("正常")
    server.api("/api/config", {
        "shared_voice_provider": "openai_audio",
        "shared_voice_asr_base_url": "http://127.0.0.1:1/v1",
        "shared_voice_tts_base_url": "http://127.0.0.1:1/v1",
        "backup_voice_provider": "openai_audio",
        "backup_voice_asr_base_url": ai.url,
        "backup_voice_tts_base_url": ai.url,
    })
    server.api("/api/model-profiles", {"id": "oai_live", "name": "Live", "llm_provider": "openai_compat", "llm_base_url": ai.url, "llm_model": "a-model", "voice_pipeline": "shared_omlx"})
    server.api("/api/profiles/qianwen", {"model_profile_id": "oai_live"})
    server.api("/api/send-text", {"text": "觸發備援"})
    expect(status_card).to_contain_text("使用備用服務")
    expect(page.locator(".pick").filter(has_text="語音")).to_contain_text("使用備用服務")


def test_voice_draft_survives_all_e16_interruptions(server, open_page, ai) -> None:
    """E-16 9 cases: typed URL and password API key stay intact across tabs, pages, character switch, toggles, tests, external updates, and gateway restart."""
    page = open_page(server, "settings/voice", allow=("WebSocket", "Failed to load resource"))
    primary_card = page.locator("section.group").filter(has=page.get_by_role("heading", name="共用語音服務"))
    primary_card.get_by_label(re.compile("服務類型")).select_option("openai_audio")
    url_box = primary_card.get_by_label("辨識伺服器網址")
    key_box = primary_card.get_by_label("辨識 API Key（選填）")
    url_box.fill(ai.url)
    key_box.fill("half-typed-secret")

    # 1) Switch settings sub-tab (voice -> look -> voice)
    page.locator(".pick").filter(has_text="外觀").click()
    expect(page.get_by_role("heading", name="外觀")).to_be_visible()
    page.locator(".pick").filter(has_text="語音").click()
    expect(url_box).to_have_value(ai.url)
    expect(key_box).to_have_value("half-typed-secret")

    # 2) Switch top-level page (settings -> memory -> settings)
    page.goto(f"{server.url}/#memory")
    expect(page.locator(".list h1")).to_have_text("記憶")
    page.goto(f"{server.url}/#settings/voice")
    expect(url_box).to_have_value(ai.url)
    expect(key_box).to_have_value("half-typed-secret")

    # 3) Character switched from watch/elsewhere
    server.api("/api/profiles/gemini/activate", {})
    page.wait_for_timeout(150)
    expect(url_box).to_have_value(ai.url)
    expect(key_box).to_have_value("half-typed-secret")

    # 4) Toggle immediate-save switch on the same page
    page.get_by_role("switch", name="避免粵語發音").click()
    page.get_by_role("radio", name=re.compile("生動")).click()
    expect(url_box).to_have_value(ai.url)
    expect(key_box).to_have_value("half-typed-secret")

    # 5) Click Test button
    primary_card.get_by_role("button", name="測試").click()
    expect(primary_card.get_by_role("status")).to_contain_text(f"辨識結果「{ai.heard}」")
    expect(url_box).to_have_value(ai.url)
    expect(key_box).to_have_value("half-typed-secret")

    # 6) Another client updates config externally
    server.api("/api/config", {"telemetry_proactive_enabled": False})
    page.wait_for_timeout(150)
    expect(url_box).to_have_value(ai.url)
    expect(key_box).to_have_value("half-typed-secret")

    # 7) Gateway restarts and WebSocket reconnects
    server.stop()
    expect(page.get_by_text("連線中斷")).to_be_visible()
    server.start()
    expect(page.get_by_text("連線中斷")).to_be_hidden(timeout=12000)
    expect(url_box).to_have_value(ai.url)
    expect(key_box).to_have_value("half-typed-secret")
