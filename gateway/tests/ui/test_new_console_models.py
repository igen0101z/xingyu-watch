"""Browser tests for 設定 → 對話模型: services and their settings, keys, voice, Meta Muse, adding and deleting."""
from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from .conftest import SIZES
from .test_new_console_character import answer, group, requests_of, toast

expect = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed", exc_type=ImportError).expect

# service, how it is stored, then what the page has: address, key, model, ways to search, thinking, temperature, what else
OFF, OWN, SX = "關閉", "模型內建", "SearXNG"
PAID = "模型內建（付費）"
SERVICES = [
    ("oMLX", {"llm_provider": "omlx"}, True, False, True, [OFF, SX], "switch", True, {"paid"}),
    ("Ollama", {"llm_preset": "ollama"}, True, True, True, [OFF, SX], "switch", True, {"paid"}),
    ("LM Studio", {"llm_preset": "lmstudio"}, True, True, True, [OFF, SX], "switch", True, {"paid"}),
    ("llama.cpp", {"llm_preset": "llamacpp"}, True, True, True, [OFF, SX], "switch", True, {"paid"}),
    ("vLLM", {"llm_preset": "vllm"}, True, True, True, [OFF, SX], "switch", True, {"paid"}),
    ("SGLang", {"llm_preset": "sglang"}, True, True, True, [OFF, SX], "switch", True, {"paid"}),
    ("DeepSeek", {"llm_preset": "deepseek"}, True, True, True, [OFF, OWN, SX], "switch", True, set()),
    ("xAI Grok", {"llm_preset": "xai"}, True, True, True, [OFF, PAID, SX], None, True, {"xai"}),
    ("Anthropic Claude", {"llm_provider": "anthropic"}, True, True, True, [OFF, PAID, SX], "switch", True, {"claude"}),
    ("GLM", {"llm_preset": "zhipu"}, True, True, True, [OFF, SX], "switch", True, set()),
    ("OpenAI", {"llm_preset": "openai"}, True, True, True, [OFF, SX], None, True, set()),
    ("OpenRouter", {"llm_preset": "openrouter"}, True, True, True, [OFF, SX], None, True, set()),
    ("Google Gemini", {"llm_provider": "gemini"}, False, True, True, [OFF, OWN, SX], "select", False, {"live"}),
    ("Meta Muse（Beta）", {"llm_provider": "muse_bridge"}, False, False, False, None, None, False, {"muse"}),
    ("其他 OpenAI 相容服務", {"llm_preset": "custom", "llm_base_url": "https://llm.example.com/v1"}, True, True, True, [OFF, SX], None, True, set()),
    # The address decides, and not what the preset still says
    ("GLM", {"llm_preset": "custom", "llm_base_url": "https://open.bigmodel.cn/api/paas/v4"}, True, True, True, [OFF, SX], "switch", True, set()),
    ("xAI Grok", {"llm_preset": "openai", "llm_base_url": "https://api.x.ai/v1"}, True, True, True, [OFF, PAID, SX], None, True, {"xai"}),
    ("其他 OpenAI 相容服務", {"llm_preset": "deepseek", "llm_base_url": "http://192.168.1.7:9000/v1"}, True, True, True, [OFF, SX], "switch", True, {"paid"}),
    ("vLLM", {"llm_preset": "vllm", "llm_base_url": "http://10.0.0.4:8000/v1"}, True, True, True, [OFF, SX], "switch", True, {"paid"}),
]
LOCAL = SERVICES[:6]


def model(server, mid: str) -> dict:
    return next(m for m in server.api("/api/model-profiles")["model_profiles"] if m["id"] == mid)


def open_model(server, open_page, mid: str, size: str = "desktop", **options):
    """The page of a model, without asking the real services what is left of the money."""
    page = open_page(server, "memory", size, **options)
    page.route("**/api/billing/**", lambda r: r.fulfill(json={"ok": True, "items": {}}))
    page.goto(f"{server.url}/#settings/model/{mid}")
    return page


@pytest.fixture
def computers():
    """Two computers with a voice service. Each writes down which key was sent to it."""
    started = []

    def start() -> tuple[str, list[str | None]]:
        keys: list[str | None] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:
                keys.append(self.headers.get("Authorization"))
                body = b'{"data": [{"id": "a-model"}], "voices": [{"id": "a-voice"}]}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=http.serve_forever, daemon=True).start()
        started.append(http)
        return f"http://127.0.0.1:{http.server_port}/v1", keys

    yield start(), start()
    for http in started:
        http.shutdown()
        http.server_close()


def choice(page, name: str):
    return page.get_by_role("combobox", name=re.compile(f"^{name}"))


def held(page, path: str) -> list:
    """Requests that wait for their answer. They come a moment after `page.expect_request` is over: wait for something on the page first."""
    waiting: list = []
    page.route(f"**/api/{path}", lambda r: waiting.append(r))
    return waiting


def worked_with(page, response) -> None:
    """The answer is there, and so is what the page made of it. `response`: what `page.expect_response` gives."""
    response.value.finished()
    page.evaluate("() => new Promise((done) => setTimeout(() => requestAnimationFrame(() => done()), 0))")


def answered(page, route, json: dict | None = None) -> None:
    """Lets a request go on that was held."""
    with page.expect_response(lambda r: r.request == route.request) as response:
        route.continue_() if json is None else route.fulfill(json=json)
    worked_with(page, response)


def a_moment(page) -> None:
    """Whatever the page was about to send is sent by now."""
    page.evaluate("() => fetch('/api/health').then((r) => r.text())")


def save(page) -> None:
    page.locator(".savebar").get_by_role("button", name="儲存").click()


def test_every_service_has_its_own_settings(server, open_page) -> None:
    server.api("/api/config", {"searxng_base_url": "http://192.168.1.20:8888"})
    for i, (_, stored, *_rest) in enumerate(SERVICES):
        server.api("/api/model-profiles", {"id": f"m{i}", "name": f"模型{i}", **stored})
    page = open_model(server, open_page, "m0")
    for i, (name, _, url, key, picks, search, think, temperature, more) in enumerate(SERVICES):
        page.goto(f"{server.url}/#settings/model/m{i}")
        expect(page.locator(".main h2")).to_have_text(f"模型{i}")
        link, box = group(page, "連線"), group(page, "回答方式")
        expect(choice(page, "服務").locator("option:checked"), str(i)).to_have_text(name)
        expect(page.locator(".side .pick[aria-current]")).to_contain_text(name)
        assert (page.get_by_label("網址", exact=True).count(), page.get_by_label("API Key", exact=True).count(), link.get_by_role("button", name="選擇").count()) == (url, key, picks), i
        assert (choice(page, "網路搜尋").locator("option").all_inner_texts() if search else choice(page, "網路搜尋").count()) == (search or 0), i
        if search:
            box.get_by_role("button", name="更多").click()
        found = "switch" if box.get_by_role("switch", name="深度思考").count() else "select" if box.get_by_role("combobox", name="深度思考").count() else None
        assert (found, page.get_by_role("spinbutton", name="溫度").count(), page.get_by_label("回答長度上限（token）").count()) == (think, temperature, bool(search)), i
        extras = {
            "paid": page.get_by_role("switch", name="標示為付費"), "xai": page.get_by_role("button", name="查詢 xAI 餘額"), "claude": page.get_by_label("支援調整溫度"),
            "live": page.get_by_role("radio", name="Gemini Live"), "muse": page.get_by_role("combobox", name=re.compile("^對話串(?!名稱)")),
        }
        assert {k for k, v in extras.items() if v.count()} == more, i
        too_wide = page.evaluate("() => [...document.querySelectorAll('.main .rows *')].filter((e) => { const r = e.getBoundingClientRect(), a = e.closest('.rows').getBoundingClientRect(); return r.width && (r.right > a.right + 1 || r.left < a.left - 1); }).length")
        assert too_wide == 0, i


def test_typed_text_and_choices_send_only_what_changed(server, open_page) -> None:
    server.api("/api/model-profiles", {"id": "ds", "name": "DeepSeek", "llm_model": "deepseek-flash", "llm_api_key": "sk-first-secret"})
    page = open_model(server, open_page, "ds")
    sent = requests_of(page)
    path, key = "model-profiles/ds", page.get_by_label("API Key", exact=True)
    expect(key).to_have_attribute("placeholder", "已儲存")
    assert "sk-first-secret" not in page.content()

    # Saved at once
    page.get_by_role("switch", name="深度思考").click()
    with page.expect_request(lambda r: r.method == "POST" and "llm_search_mode" in (r.post_data or "")):
        choice(page, "網路搜尋").select_option("off")
    toast(page, "已儲存")
    assert sent == [("POST", path, {"llm_disable_thinking": False}), ("POST", path, {"llm_search_mode": "off"})]

    # Typed, and out of range
    sent.clear()
    group(page, "回答方式").get_by_role("button", name="更多").click()
    page.get_by_label("回答長度上限（token）").fill("99999")
    page.get_by_label("保留對話輪數").fill("")
    save(page)
    toast(page, "請輸入數值")
    assert sent == []
    page.get_by_label("保留對話輪數").fill("12")
    page.get_by_label("溫度").fill("3")
    page.get_by_label("名稱", exact=True).fill(" 便宜的 ")
    page.get_by_label("模型", exact=True).fill("deepseek-chat")
    save(page)
    expect(page.locator(".savebar")).to_be_hidden()
    assert sent == [("POST", path, {"name": "便宜的", "llm_model": "deepseek-chat", "llm_max_tokens": 2048, "llm_temperature": 2})]
    expect(page.get_by_label("回答長度上限（token）")).to_have_value("2048")
    expect(page.get_by_label("保留對話輪數")).to_have_value("12")
    expect(page.locator(".main h2")).to_have_text("便宜的")

    # A new key is sent, an empty box is not, and removing it asks first
    sent.clear()
    key.fill(" sk-second ")
    save(page)
    expect(key).to_have_value("")
    assert sent == [("POST", path, {"llm_api_key": "sk-second"})]
    row = group(page, "連線")
    row.get_by_role("button", name="清除").click()
    answer(page, "取消", says="清除後須重新輸入")
    assert len(sent) == 1
    row.get_by_role("button", name="清除").click()
    answer(page, "清除")
    expect(key).to_have_attribute("placeholder", "尚未設定")
    assert sent[1:] == [("POST", path, {"llm_api_key": ""})]
    assert not model(server, "ds")["llm_api_key_set"]

    page.get_by_label("名稱", exact=True).fill("  ")
    save(page)
    toast(page, "請輸入名稱")
    page.locator(".savebar").get_by_role("button", name="捨棄變更").click()
    expect(page.get_by_label("名稱", exact=True)).to_have_value("便宜的")


def test_another_address_says_that_the_key_has_to_be_typed_again(server, open_page) -> None:
    server.api("/api/model-profiles", {"id": "my", "name": "自己架的", "llm_preset": "custom", "llm_base_url": "http://192.168.1.7:9000/v1", "llm_model": "my-m", "llm_api_key": "secret"})
    page = open_model(server, open_page, "my")
    key, url = page.get_by_label("API Key", exact=True), page.get_by_label("網址", exact=True)
    url.fill("http://192.168.1.7:9000/v2")  # the same computer
    expect(key).to_have_attribute("placeholder", "已儲存")
    url.fill("http://192.168.1.8:9000/v1")
    expect(key).to_have_attribute("placeholder", "網址已變更，請重新輸入金鑰")
    expect(group(page, "連線").get_by_role("button", name="清除")).to_have_count(0)
    save(page)
    expect(key).to_have_attribute("placeholder", "選填")
    assert not model(server, "my")["llm_api_key_set"]


def test_moving_to_another_service(server, open_page) -> None:
    server.api("/api/config", {"searxng_base_url": "http://192.168.1.20:8888"})
    # Before the page is opened: the answer to something that was saved may come late, with a list from before this one (C-61)
    server.api("/api/model-profiles", {"id": "gem", "name": "G", "llm_provider": "gemini", "voice_pipeline": "gemini_live"})
    server.api("/api/model-profiles", {"id": "ds", "name": "DeepSeek", "llm_model": "deepseek-chat", "llm_api_key": "sk-deepseek"})
    page = open_model(server, open_page, "ds")
    sent, path = requests_of(page), "model-profiles/ds"
    service, key = choice(page, "服務"), page.get_by_label("API Key", exact=True)
    url, name, search = page.get_by_label("網址", exact=True), page.get_by_label("模型", exact=True), choice(page, "網路搜尋")
    expect(search).to_have_value("native")

    # Only filled in, and going back brings the stored values back (C-20: cloud service leaves model blank)
    service.select_option("openai")
    expect(url).to_have_value("https://api.openai.com/v1")
    expect(name).to_have_value("")
    expect(key).to_have_attribute("placeholder", "網址已變更，請重新輸入金鑰")
    expect(search).to_have_value("off")  # OpenAI has no search of its own here
    expect(page.get_by_text("須重新輸入金鑰")).to_be_visible()
    assert sent == []
    service.select_option("deepseek")
    expect(url).to_have_value("https://api.deepseek.com/v1")
    expect(search).to_have_value("native")
    expect(page.locator(".savebar")).to_be_hidden()

    # Saved without a key: the old one must not go along
    service.select_option("ollama")
    expect(search).to_have_value("searxng")
    search.select_option("off")
    assert sent == []
    name.fill("qwen3:8b")
    save(page)
    expect(page.locator(".savebar")).to_be_hidden()
    assert sent == [("POST", path, {"llm_provider": "openai_compat", "llm_preset": "ollama", "llm_base_url": "http://127.0.0.1:11434/v1", "llm_model": "qwen3:8b", "llm_api_key": "", "llm_search_mode": "off"})]
    assert not model(server, "ds")["llm_api_key_set"]
    expect(page.get_by_text("OLLAMA_HOST=0.0.0.0")).to_be_visible()

    # With a key; C-20 requires selecting a model before saving with a key
    sent.clear()
    service.select_option("anthropic")
    key.fill("sk-ant")
    save(page)
    toast(page, "請先選擇模型")
    assert sent == []
    name.fill("claude-chosen")
    save(page)
    expect(page.locator(".savebar")).to_be_hidden()
    assert sent == [("POST", path, {"llm_provider": "anthropic", "llm_preset": "custom", "llm_base_url": "https://api.anthropic.com", "llm_model": "claude-chosen", "llm_api_key": "sk-ant", "llm_search_mode": "off"})]
    assert model(server, "ds")["llm_api_key_set"]

    # Gemini Live cannot stay with a model that is no longer Gemini
    page.goto(f"{server.url}/#settings/model/gem")
    expect(page.get_by_role("radio", name="Gemini Live")).to_have_attribute("aria-checked", "true")
    service.select_option("deepseek")
    expect(page.get_by_role("radio", name="Gemini Live")).to_have_count(0)
    expect(page.get_by_role("radio", name="使用共用服務")).to_have_attribute("aria-checked", "true")
    save(page)
    expect(page.locator(".savebar")).to_be_hidden()
    assert model(server, "gem")["voice_pipeline"] == "shared_omlx"

    service.select_option("muse_bridge")
    expect(url).to_have_count(0)
    save(page)
    expect(page.get_by_role("combobox", name=re.compile("^對話串(?!名稱)"))).to_be_visible()
    assert [model(server, "gem")[k] for k in ("llm_provider", "llm_model", "llm_base_url", "llm_search_mode")] == ["muse_bridge", "meta-muse", "", "off"]


def test_from_each_service_to_the_next(server, open_page) -> None:
    """What is stored afterwards is the same as for a new model of that service, and no key ever goes along."""
    fields = ("llm_provider", "llm_preset", "llm_base_url", "llm_model")
    server.api("/api/model-profiles", {"id": "one", "name": "一個"})
    page = open_model(server, open_page, "one")
    order = [SERVICES[i] for i in (13, 6, 0, 12, 1, 8, 14, 7, 5, 9, 10, 2, 11, 3, 12, 4, 13, 8, 0, 6)]
    for n, (name, stored, *_rest) in enumerate(order):
        choice(page, "服務").select_option(label=name)
        if "llm_base_url" in stored:
            page.get_by_label("網址", exact=True).fill(stored["llm_base_url"])
        save(page)
        expect(page.locator(".savebar")).to_be_hidden()
        expect(page.locator(".side .pick[aria-current]")).to_contain_text(name)
        fresh = server.api("/api/model-profiles", {"id": f"f{n}", "name": "新的", "llm_preset": "custom", **stored})["model_profile"]
        now = model(server, "one")
        assert {f: now[f] for f in fields} == {f: fresh[f] for f in fields}, name
        assert not now["llm_api_key_set"], name
        if page.get_by_label("API Key", exact=True).count():
            page.get_by_label("API Key", exact=True).fill(f"key-for-{n}")
            if page.get_by_label("模型", exact=True).count() and not page.get_by_label("模型", exact=True).input_value():
                save(page)
                toast(page, "請先選擇模型")
                assert not model(server, "one")["llm_api_key_set"], name
                page.get_by_label("模型", exact=True).fill(f"picked-{n}")
            save(page)
            expect(page.locator(".savebar")).to_be_hidden()
            assert model(server, "one")["llm_api_key_set"], name


def test_a_voice_service_of_its_own(server, open_page, ai) -> None:
    server.api("/api/model-profiles", {"id": "ds", "name": "DeepSeek"})
    server.api("/api/profiles/qianwen", {"model_profile_id": "ds"})
    page = open_model(server, open_page, "ds")
    voice, sent, path = group(page, "語音服務"), requests_of(page), "model-profiles/ds"
    everything = {k: "" for k in ("voice_base_url", "voice_api_key", "voice_tts_base_url", "voice_tts_api_key", "asr_model", "tts_base_model", "tts_design_model", "tts_custom_voice_model", "voice_tts_model", "voice_tts_voice")}
    expect(voice.get_by_role("radio", name="使用共用服務")).to_have_attribute("aria-checked", "true")

    # Chosen by mistake: nothing was sent, and nothing is left
    voice.get_by_role("radio", name="獨立設定").click()
    voice.get_by_role("radio", name="使用共用服務").click()
    expect(page.locator(".savebar")).to_be_hidden()
    voice.get_by_role("radio", name="獨立設定").click()
    voice.get_by_label("oMLX 網址").fill("http://192.168.1.9:8000/v1")
    voice.get_by_role("radio", name="使用共用服務").click()
    answer(page, "取消", says="將會遺失")
    expect(voice.get_by_label("oMLX 網址")).to_have_value("http://192.168.1.9:8000/v1")
    voice.get_by_role("radio", name="使用共用服務").click()
    answer(page, "繼續")
    expect(page.locator(".savebar")).to_be_hidden()
    assert sent == []

    # Another Mac
    voice.get_by_role("radio", name="獨立設定").click()
    expect(voice.get_by_label("oMLX 網址")).to_have_value("")
    voice.get_by_label("oMLX 網址").fill("http://192.168.1.9:8000/v1")
    voice.get_by_label("API Key（選填）").fill("mac-key")
    voice.get_by_label("辨識模型名稱").fill("mac-asr")
    save(page)
    expect(page.locator(".savebar")).to_be_hidden()
    assert sent == [("POST", path, {**everything, "voice_pipeline": "custom_omlx", "voice_base_url": "http://192.168.1.9:8000/v1", "voice_api_key": "mac-key", "asr_model": "mac-asr"})]
    expect(voice.get_by_label("API Key（選填）")).to_have_attribute("placeholder", "已儲存")

    # One field of the same service: only that one
    sent.clear()
    voice.get_by_label("辨識模型名稱").fill("mac-asr-2")
    save(page)
    expect(page.locator(".savebar")).to_be_hidden()
    assert sent == [("POST", path, {"asr_model": "mac-asr-2"})]

    # Another type starts empty; 千問 has no voice name for it yet, so it asks
    sent.clear()
    kind = voice.get_by_role("combobox", name="服務類型")
    kind.select_option("openai_audio")
    expect(voice.get_by_label("辨識伺服器網址")).to_have_value("")
    expect(voice.get_by_label("辨識 API Key（選填）")).to_have_attribute("placeholder", "本機可留空")
    kind.select_option("custom_omlx")  # and back again
    expect(voice.get_by_label("辨識模型名稱")).to_have_value("mac-asr-2")
    expect(page.locator(".savebar")).to_be_hidden()
    kind.select_option("openai_audio")
    voice.get_by_label("辨識伺服器網址").fill(ai.url)
    voice.locator(".row").filter(has_text="合成模型名稱").get_by_role("button", name="選擇").click()
    page.get_by_role("dialog").get_by_role("button", name="a-model").click()
    expect(voice.get_by_label("合成模型名稱")).to_have_value("a-model")
    assert sent == [("POST", f"{path}/models", {"target": "voice_tts", "provider": "openai_compat", "category": "tts", "voice_pipeline": "openai_audio", "base_url": ai.url, "api_key": ""})]
    sent.clear()
    save(page)
    answer(page, "取消", says="千問")
    assert [s for s in sent if s[1] == path] == []
    save(page)
    answer(page, "繼續")
    expect(page.locator(".savebar")).to_be_hidden()
    assert sent == [("POST", path, {**everything, "voice_pipeline": "openai_audio", "voice_base_url": ai.url, "voice_tts_model": "a-model"})]
    now = model(server, "ds")
    assert (now["asr_model"], now["voice_api_key_set"]) == ("", False)  # nothing of the Mac is left

    # Back to the shared service: at once. What it had is not shown again as if it belonged to another type
    sent.clear()
    voice.get_by_role("radio", name="使用共用服務").click()
    answer(page, "繼續", says="將會遺失")
    toast(page, "已儲存")
    expect(voice.get_by_role("radio", name="使用共用服務")).to_have_attribute("aria-checked", "true")
    assert sent == [("POST", path, {**everything, "voice_pipeline": "shared_omlx"})]
    voice.get_by_role("radio", name="獨立設定").click()
    expect(voice.get_by_label("oMLX 網址")).to_have_value("")


def test_gemini_live_and_the_borrowed_key(server, open_page) -> None:
    server.api("/api/model-profiles", {"id": "second", "name": "第二個", "llm_provider": "gemini"})
    server.api("/api/model-profiles/gemini", {"llm_api_key": "AIza-secret", "llm_model": "gemini-test"})
    page = open_model(server, open_page, "second")
    key, link, sent = page.get_by_label("API Key", exact=True), group(page, "連線"), requests_of(page)
    expect(key).to_have_attribute("placeholder", "未設定，目前使用內建 Gemini 的金鑰")
    expect(link.get_by_role("button", name="清除")).to_have_count(0)
    page.get_by_role("radio", name="Gemini Live").click()
    page.get_by_label("Gemini 聲音").select_option("Leda")
    with page.expect_request(lambda r: r.method == "POST" and "llm_thinking_level" in (r.post_data or "")):
        page.get_by_role("combobox", name="深度思考").select_option("high")
    toast(page, "已儲存")
    path = "model-profiles/second"
    assert sent == [("POST", path, {"voice_pipeline": "gemini_live"}), ("POST", path, {"gemini_voice_name": "Leda"}), ("POST", path, {"llm_thinking_level": "high"})]
    page.goto(f"{server.url}/#settings/model/gemini")
    link.get_by_role("button", name="清除").click()
    answer(page, "清除")
    expect(key).to_have_attribute("placeholder", "尚未設定")
    assert not model(server, "second")["llm_api_key_set"]

    # Now the search of the memories uses the key of the other one, when it is done with Gemini
    server.api("/api/model-profiles/second", {"llm_api_key": "AIza-own", "llm_model": "gemini-test"})
    page.goto(f"{server.url}/#settings/model/second")
    link.get_by_role("button", name="清除").click()
    answer(page, "取消", says="清除後須重新輸入")
    server.api("/api/config", {"memory_embedding_provider": "gemini", "memory_embedding_model": "embedder"})
    page.reload()
    link.get_by_role("button", name="清除").click()
    answer(page, "取消", says="記憶搜尋也將無法使用")


def test_what_claude_can_do_is_found_out_or_chosen(server, open_page) -> None:
    server.api("/api/model-profiles", {"id": "c", "name": "C", "llm_provider": "anthropic"})
    page = open_model(server, open_page, "c")
    sent = requests_of(page)
    group(page, "回答方式").get_by_role("button", name="更多").click()
    for label, key in (("支援關閉深度思考", "llm_supports_disable_thinking"), ("支援調整溫度", "llm_supports_temperature")):
        box = page.get_by_label(label)
        for choice, value in (("no", False), ("yes", True), ("auto", None)):
            with page.expect_response("**/api/model-profiles/c"):
                box.select_option(choice)
            expect(box).to_have_value(choice)
            assert sent[-1] == ("POST", "model-profiles/c", {key: value})
            assert model(server, "c")[key] is value
    page.get_by_label("溫度", exact=False).first.fill("1.7")
    save(page)
    expect(page.locator(".savebar")).to_be_hidden()
    assert sent[-1][2] == {"llm_temperature": 1}


def test_testing_saves_first_and_tells_what_it_found(server, open_page, ai) -> None:
    server.api("/api/model-profiles", {"id": "my", "name": "自己架的", "llm_preset": "custom", "llm_base_url": "http://127.0.0.1:9/v1", "llm_model": "a-model"})
    page = open_model(server, open_page, "my")
    go, result, sent = page.get_by_role("button", name="測試連線"), page.locator(".main .note"), requests_of(page)
    go.click()
    expect(result).to_contain_text("連線失敗", timeout=20_000)  # Windows tries a closed port for seconds before it gives up
    expect(result).to_have_class(re.compile("bad"))
    page.get_by_label("網址", exact=True).fill(ai.url)
    sent.clear()
    go.click()
    expect(result).to_have_text("連線正常：a-model")
    assert sent == [("POST", "model-profiles/my", {"llm_base_url": ai.url}), ("POST", "model-profiles/my/test", {})]
    page.get_by_label("模型", exact=True).fill("nobody")
    go.click()
    expect(result).to_contain_text("清單中找不到「nobody」")

    # A voice service of its own is tested as well: the model answers, the voice does not
    server.api("/api/model-profiles/my", {"voice_pipeline": "openai_audio", "voice_base_url": "http://127.0.0.1:9/v1"})
    go.click()
    expect(result).to_contain_text("語音測試失敗：")
    expect(result).to_have_class(re.compile("bad"))
    server.api("/api/model-profiles/my", {"voice_base_url": ai.url})
    go.click()
    expect(result).to_contain_text("語音正常")
    page.goto(f"{server.url}/#settings/model/qwen")
    expect(result).to_have_count(0)

    # Not saved: not tested either
    page.goto(f"{server.url}/#settings/model/my")
    page.get_by_label("名稱", exact=True).fill(" ")
    sent.clear()
    go.click()
    toast(page, "請輸入名稱")
    assert sent == []


def test_what_is_left_of_the_money(server, open_page) -> None:
    ids = {
        "deepseek": ({"status": "ok", "supported": True, "provider": "deepseek", "currency": "CNY", "formatted": "¥3.20", "low_balance": True, "topped_up_balance": 3, "granted_balance": 0.2}, ["¥3.20", "儲值 ¥3.00、贈送 ¥0.20", "即將用盡"]),
        "xai": ({"status": "needs_key", "supported": True, "provider": "xai"}, ["無法查詢", "Management Key"]),
        "openrouter": ({"status": "ok", "supported": True, "provider": "openrouter", "currency": "USD", "formatted": "$8.10", "total_usage": 1.9}, ["$8.10", "累計使用 $1.90"]),
        "anthropic": ({"status": "usage_only", "supported": False}, ["花費", "$0.123", "此金額為估計值"]),
        "local": ({"status": "local_free", "supported": False}, ["免費"]),
        "openai_compat": ({"status": "usage_only", "supported": False}, ["此服務不支援餘額查詢"]),
        "broken": ({"status": "error", "supported": True, "provider": "deepseek", "error": "HTTP 401: no"}, ["查詢失敗", "HTTP 401: no"]),
    }
    usage = {"today": {"requests": 7, "total_tokens": 15300, "search_calls": 2}, "month": {"requests": 91, "total_tokens": 1240000, "cost_usd": 0.1234, "estimated": True}}
    for kind in ids:
        server.api("/api/model-profiles", {"id": kind, "name": kind, "llm_provider": "anthropic" if kind == "anthropic" else "openai_compat"})
    page = open_page(server, "memory")
    items = {k: {"model_profile_id": k, "billing_provider": "deepseek" if k == "broken" else k, "balance": b, "usage": usage} for k, (b, _) in ids.items()}
    page.route("**/api/billing/summary*", lambda r: r.fulfill(json={"ok": True, "items": items}))
    page.route("**/billing?refresh=1", lambda r: r.fulfill(json={**items["deepseek"], "balance": {**ids["deepseek"][0], "formatted": "¥99.00", "low_balance": False}}))
    for kind, (balance, words) in ids.items():
        page.goto(f"{server.url}/#settings/model/{kind}")
        money = group(page, "用量")
        for text in ("7 次", "15.3K token・搜尋 2 次", "91 次", "約 1.2M token・$0.123", *words):
            expect(money).to_contain_text(text)
        expect(money.get_by_role("button", name="更新餘額")).to_have_count(int(balance["supported"]))
    expect(page.locator(".side .pick").filter(has_text="openrouter")).to_contain_text("$8.10")
    page.goto(f"{server.url}/#settings/model/deepseek")
    group(page, "用量").get_by_role("button", name="更新餘額").click()
    expect(group(page, "用量")).to_contain_text("¥99.00")


def test_add_and_delete(server, open_page, ai) -> None:
    page = open_model(server, open_page, "qwen")
    sent = requests_of(page)
    page.get_by_role("button", name="新增模型").click()
    box = page.get_by_role("dialog").first
    expect(box.get_by_label("網址")).to_have_value("https://api.deepseek.com/v1")
    box.get_by_label("API Key").fill("sk-for-deepseek")
    box.get_by_role("button", name="OpenAI", exact=True).click()
    expect(box.get_by_label("API Key")).to_have_value("")  # a key never goes along to another service
    expect(box.get_by_label("名稱")).to_have_value("OpenAI")
    box.get_by_label("名稱").fill("我的模型")
    box.get_by_role("button", name="其他 OpenAI 相容服務").click()
    expect(box.get_by_label("名稱")).to_have_value("我的模型")  # typed, so it stays
    box.get_by_label("網址").fill(ai.url)
    box.get_by_label("API Key").fill(" k ")
    box.get_by_role("button", name="選擇").click()
    page.get_by_role("dialog").last.get_by_role("button", name="a-model").click()
    expect(box.locator("#m-new-model")).to_have_value("a-model")
    box.get_by_label("ID（選填）").fill("qwen")
    box.get_by_role("button", name="建立").click()
    expect(box.get_by_role("alert")).to_contain_text("已被使用")
    box.get_by_label("ID（選填）").fill("mine")
    box.get_by_role("button", name="建立").click()
    toast(page, "已建立「我的模型」")
    assert sent == [
        ("POST", "models/discover", {"provider": "openai_compat", "preset": "custom", "base_url": ai.url, "api_key": "k", "category": "llm"}),
        ("POST", "model-profiles", {"id": "mine", "name": "我的模型", "llm_provider": "openai_compat", "llm_preset": "custom", "llm_base_url": ai.url, "llm_model": "a-model", "llm_api_key": "k", "voice_pipeline": "shared_omlx"}),
    ]
    assert page.url.endswith("#settings/model/mine")

    # Each service can be added as it comes
    for name, *_ in (*LOCAL, SERVICES[12], SERVICES[13]):
        page.get_by_role("button", name="新增模型").click()
        box.get_by_role("button", name=name, exact=True).click()
        box.get_by_role("button", name="建立").click()
        expect(page.locator(".side .pick[aria-current]")).to_contain_text(name)

    # Deleting: not the built-in ones, not the ones in use
    page.goto(f"{server.url}/#settings/model/qwen")
    remove = page.get_by_role("button", name="刪除", exact=True)
    expect(remove).to_be_disabled()
    expect(page.get_by_text("無法刪除內建模型")).to_be_visible()
    server.api("/api/profiles/gemini", {"model_profile_id": "mine"})
    page.goto(f"{server.url}/#settings/model/mine")
    expect(page.get_by_text("無法刪除使用中的模型（哈基米）")).to_be_visible()
    expect(remove).to_be_disabled()
    server.api("/api/profiles/gemini", {"model_profile_id": "gemini"})
    page.get_by_label("名稱", exact=True).fill("沒存的")
    remove.click()
    answer(page, "刪除", says="確定要刪除「我的模型」嗎？")
    toast(page, "已刪除「我的模型」")
    expect(page.locator(".side")).not_to_contain_text("我的模型")
    assert "mine" not in {m["id"] for m in server.api("/api/model-profiles")["model_profiles"]}


def test_meta_muse_pairing(server, open_page, tmp_path) -> None:
    server.api("/api/model-profiles", {"id": "muse", "name": "Muse", "llm_provider": "muse_bridge"})
    state = {"now": {"paired": False, "connected": False, "state": "unpaired"}}
    page = open_page(server, "memory", allow=("Failed to load resource",))
    taken: list = []

    def muse(route) -> None:
        r = route.request
        if r.method == "DELETE":
            state["now"] = {"paired": False, "connected": False, "state": "unpaired"}
        elif r.url.endswith("/import-pairing"):
            taken.append(json.loads(r.post_data))
            if "pairing" not in taken[-1].get("bundle", {"pairing": 1}):
                return route.fulfill(status=400, json={"detail": "缺少 pairing 憑證內容"})
            state["now"] = {"paired": True, "connected": False, "state": "auth_error", "last_error": "HTTP 401", "muse_name": "小繆", "username": "me", "vm_name": "vm-1", "has_sdk_token": True, "sdk_token_masked": "mgst_…9"}
        route.fulfill(json={"ok": True, "status": state["now"]})

    page.route("**/api/muse/**", muse)
    page.goto(f"{server.url}/#settings/model/muse")
    link, sent = group(page, "連線"), requests_of(page)
    expect(link).to_contain_text("尚未配對")
    expect(link.get_by_role("button", name="解除配對")).to_have_count(0)

    link.get_by_role("button", name="匯入配對憑證").click()
    box = page.get_by_role("dialog")
    go = box.get_by_role("button", name="匯入並連線")
    go.click()
    expect(box.get_by_role("alert")).to_contain_text("請選擇檔案")
    for wrong in ("{not json", "[]", "3"):
        box.get_by_label("或貼上檔案內容").fill(wrong)
        go.click()
        expect(box.get_by_role("alert")).to_contain_text("JSON 格式錯誤")
    box.get_by_label("或貼上檔案內容").fill('{"other": 1}')
    go.click()
    expect(box.get_by_role("alert")).to_contain_text("缺少 pairing 憑證內容")
    bundle = tmp_path / "muse_pairing_bundle.json"
    bundle.write_text('{"pairing": {"access_token": "a", "refresh_token": "b"}}', encoding="utf-8")
    box.locator('input[type="file"]').set_input_files(str(bundle))
    expect(box).to_contain_text("muse_pairing_bundle.json")
    box.get_by_label("SDK Token（選填）").fill("mgst_x")
    go.click()
    expect(box).to_have_count(0)
    assert taken[-1] == {"bundle": {"pairing": {"access_token": "a", "refresh_token": "b"}}, "sdk_token": "mgst_x"}
    for text in ("憑證已失效", "分身：小繆", "帳號：me", "主機：vm-1", "SDK Token：mgst_…9", "HTTP 401"):
        expect(link).to_contain_text(text)
    expect(group(page, "用量")).to_contain_text("憑證已失效")
    state["now"] = {**state["now"], "connected": True, "state": "connected", "last_error": ""}
    link.get_by_role("button", name="重新檢查連線").click()
    expect(link).to_contain_text("已連線")
    expect(group(page, "用量")).to_contain_text("已連線")

    # Which conversation, and how she speaks
    sent.clear()
    page.get_by_role("combobox", name=re.compile("^對話串(?!名稱)")).select_option("own")
    name = page.get_by_label("對話串名稱")
    expect(name).to_have_value("watchbot-wearable")
    name.fill("我的手錶")
    page.get_by_label("朗讀句數上限").fill("50")
    save(page)
    expect(page.locator(".savebar")).to_be_hidden()
    page.get_by_role("switch", name="簡短回答").click()
    page.get_by_role("combobox", name=re.compile("^對話串(?!名稱)")).select_option("app")
    expect(name).to_have_count(0)
    path = "model-profiles/muse"
    assert sent == [
        ("POST", path, {"muse_session_id": "watchbot-wearable"}), ("POST", path, {"muse_session_id": "我的手錶", "muse_max_spoken_sentences": 20}),
        ("POST", path, {"muse_wearable_hint": False}), ("POST", path, {"muse_session_id": ""}),
    ]

    link.get_by_role("button", name="解除配對").click()
    answer(page, "取消", says="Settings → Devices")
    expect(link).to_contain_text("已連線")
    link.get_by_role("button", name="解除配對").click()
    answer(page, "解除配對")
    expect(link).to_contain_text("尚未配對")


def test_typed_text_survives_everything_else(server, open_page) -> None:
    server.api("/api/model-profiles", {"id": "ds", "name": "DeepSeek", "llm_model": "ds-m", "llm_api_key": "old"})
    page = open_model(server, open_page, "ds", allow=("WebSocket", "Failed to load resource", "ERR_"))
    name, key, url = page.get_by_label("名稱", exact=True), page.get_by_label("API Key", exact=True), page.get_by_label("網址", exact=True)
    dot = page.locator(".side .pick[aria-current] .dot")

    def still() -> None:
        expect(name).to_have_value("打到一半")
        expect(key).to_have_value("sk-half")
        expect(url).to_have_value("https://api.deepseek.com/beta")
        expect(dot).to_be_visible()

    name.fill("打到一半")
    key.fill("sk-half")
    url.fill("https://api.deepseek.com/beta")
    still()
    page.goto(f"{server.url}/#settings/model/qwen")  # another model and back
    expect(name).to_have_value("Qwen")
    expect(key).to_have_count(0)
    page.goto(f"{server.url}/#settings/voice")  # another part of the settings
    expect(page.get_by_role("heading", name="共用語音服務")).to_be_visible()
    page.goto(f"{server.url}/#character")  # another page
    page.goto(f"{server.url}/#settings/model/ds")
    still()
    server.api("/api/profiles/gemini/activate", {})  # the watch chooses another character
    server.api("/api/model-profiles/ds", {"llm_context_turns": 20})  # another window
    expect(page.get_by_text("保留 20 輪")).to_be_visible()
    page.get_by_role("switch", name="深度思考").click()  # a switch on the same page
    toast(page, "已儲存")
    still()
    assert model(server, "ds")["name"] == "DeepSeek"
    page.route("**/api/model-profiles/ds", lambda r: r.fulfill(status=500, json={"detail": "磁碟滿了"}))
    page.get_by_role("button", name="測試連線").click()  # saving fails, so nothing is tested
    toast(page, "操作失敗：磁碟滿了")
    choice(page, "網路搜尋").select_option("off")
    expect(choice(page, "網路搜尋")).to_have_value("native")
    still()
    page.unroute("**/api/model-profiles/ds")
    server.stop()  # the Gateway starts again
    expect(page.get_by_text("連線中斷")).to_be_visible(timeout=15000)
    server.start()
    expect(page.get_by_text("連線中斷")).to_be_hidden(timeout=15000)
    still()
    save(page)
    expect(page.locator(".savebar")).to_be_hidden()
    now = model(server, "ds")
    assert (now["name"], now["llm_base_url"], now["llm_context_turns"]) == ("打到一半", "https://api.deepseek.com/beta", 20)


def test_a_slow_save_belongs_to_the_model_it_was_started_for(server, open_page) -> None:
    """Meanwhile another model with typed text is opened."""
    server.api("/api/model-profiles", {"id": "one", "name": "第一個", "llm_provider": "omlx"})
    server.api("/api/model-profiles", {"id": "two", "name": "第二個", "llm_provider": "omlx"})
    page = open_model(server, open_page, "two")
    name = page.get_by_label("名稱", exact=True)
    name.fill("第二個打到一半")
    page.goto(f"{server.url}/#settings/model/one")
    name.fill("第一個改好了")
    waiting = held(page, "model-profiles/one")
    with page.expect_request("**/api/model-profiles/one"):
        save(page)
    page.goto(f"{server.url}/#settings/model/two")
    expect(name).to_have_value("第二個打到一半")
    waiting[0].continue_()
    expect(page.locator(".side")).to_contain_text("第一個改好了")
    expect(name).to_have_value("第二個打到一半")
    assert (model(server, "one")["name"], model(server, "two")["name"]) == ("第一個改好了", "第二個")
    expect(page.locator(".side .pick").filter(has_text="第一個").locator(".dot")).to_have_count(0)
    page.goto(f"{server.url}/#settings/model/one")
    expect(name).to_have_value("第一個改好了")


def test_the_key_for_hearing_is_not_sent_to_the_computer_that_speaks(server, open_page, computers) -> None:
    (hears, _), (speaks, keys) = computers
    server.api("/api/model-profiles", {"id": "ds", "name": "DeepSeek"})
    page = open_model(server, open_page, "ds")
    own = group(page, "語音服務")
    own.get_by_role("radio", name="獨立設定").click()
    own.get_by_role("combobox", name="服務類型").select_option("openai_audio")

    def try_both(form) -> None:
        for row, title in (("合成模型名稱", "選擇"), ("預設聲音名稱", "選擇")):
            form.locator(".row").filter(has_text=row).get_by_role("button", name=title).click()
            page.get_by_role("dialog").get_by_role("button", name=re.compile("^a-(model|voice)")).click()

    def fill(form) -> None:
        form.get_by_label("辨識伺服器網址").fill(hears)
        form.get_by_label("辨識 API Key（選填）").fill("sk-hearing")
        form.get_by_label("合成伺服器網址").fill(speaks)

    fill(own)
    try_both(own)
    assert keys == [None, None]
    own.get_by_label("合成 API Key（選填）").fill("sk-speaking")
    try_both(own)
    assert keys[2:] == ["Bearer sk-speaking"] * 2
    own.get_by_label("合成 API Key（選填）").fill("")
    own.get_by_label("辨識伺服器網址").fill(speaks)  # both on the same computer: one key is enough
    own.get_by_label("辨識 API Key（選填）").fill("sk-hearing")  # the one from before was for the other computer (C-66)
    try_both(own)
    assert keys[4:] == ["Bearer sk-hearing"] * 2

    # The shared service has the same rows
    keys.clear()
    page.goto(f"{server.url}/#settings/voice")
    shared = group(page, "共用語音服務")
    shared.get_by_role("combobox", name="服務類型").select_option("openai_audio")
    fill(shared)
    try_both(shared)
    assert keys == [None, None]


def test_the_page_says_when_a_key_will_not_be_kept(server, open_page) -> None:
    server.api("/api/model-profiles", {"id": "c", "name": "C", "llm_provider": "anthropic", "llm_model": "ant-m", "llm_api_key": "k", "voice_pipeline": "custom_omlx", "voice_base_url": "http://mac-a:8000/v1", "voice_api_key": "v"})
    server.api("/api/model-profiles", {"id": "bare", "name": "B", "llm_preset": "custom", "llm_base_url": "llm.example.com/v1", "llm_model": "bare-m", "llm_api_key": "k"})
    page = open_model(server, open_page, "c")
    key, url = page.get_by_label("API Key", exact=True), page.get_by_label("網址", exact=True)
    kept, gone = "已儲存", "網址已變更，請重新輸入金鑰"
    url.fill("")  # the same as the official address
    expect(key).to_have_attribute("placeholder", kept)
    save(page)
    expect(page.locator(".savebar")).to_be_hidden()
    url.fill("https://proxy.example.com")
    expect(key).to_have_attribute("placeholder", gone)
    save(page)
    expect(key).to_have_attribute("placeholder", "尚未設定")

    voice = group(page, "語音服務")
    voice_key, address = voice.get_by_label("API Key（選填）"), voice.get_by_label("oMLX 網址")
    expect(voice_key).to_have_attribute("placeholder", kept)
    address.fill("http://mac-a:8000/v2")
    expect(voice_key).to_have_attribute("placeholder", kept)
    address.fill("http://mac-b:8000/v1")
    expect(voice_key).to_have_attribute("placeholder", "網址已變更，請重新輸入")
    page.locator(".savebar").get_by_role("button", name="捨棄變更").click()
    voice.get_by_role("button", name="清除").click()
    answer(page, "取消", says="清除後須重新輸入")
    assert model(server, "c")["voice_api_key_set"]

    page.goto(f"{server.url}/#settings/model/bare")
    url.fill("https://llm.example.com/v1")
    expect(key).to_have_attribute("placeholder", kept)
    save(page)
    expect(page.locator(".savebar")).to_be_hidden()
    assert model(server, "bare")["llm_api_key_set"]


def test_an_address_can_make_it_another_service(server, open_page) -> None:
    server.api("/api/model-profiles", {"id": "v", "name": "V", "llm_preset": "vllm", "llm_model": "x", "llm_temperature": 1.6})
    page = open_model(server, open_page, "v")
    expect(page.get_by_text("若模型在其他電腦上執行")).to_be_visible()
    page.get_by_label("網址", exact=True).fill("http://192.168.127.5:8000/v1")
    expect(page.get_by_text("若無法連線，請確認該電腦已開機")).to_be_visible()
    page.get_by_label("網址", exact=True).fill("https://api.openai.com/v1")
    save(page)
    expect(page.locator(".side .pick[aria-current]")).to_contain_text("OpenAI")
    expect(page.locator(".savebar")).to_be_hidden()
    assert (model(server, "v")["llm_preset"], model(server, "v")["is_local_endpoint"]) == ("openai", False)
    choice(page, "服務").select_option("anthropic")  # takes no more than 1
    save(page)
    expect(page.locator(".savebar")).to_be_hidden()
    assert model(server, "v")["llm_temperature"] == 1


def test_a_list_does_not_outlive_its_model_and_a_failed_choice_goes_back(server, open_page, ai) -> None:
    for mid in ("one", "two"):
        server.api("/api/model-profiles", {"id": mid, "name": mid, "llm_provider": "anthropic", "llm_base_url": "http://127.0.0.1:9", "llm_model": f"model-{mid}"})
    page = open_model(server, open_page, "one", allow=("Failed to load resource",))
    page.goto(f"{server.url}/#settings/model/two")
    group(page, "連線").get_by_role("button", name="選擇").click()
    expect(page.get_by_role("dialog")).to_be_visible()
    page.go_back()
    expect(page.locator(".main h2")).to_have_text("one")
    expect(page.get_by_role("dialog")).to_have_count(0)

    page.route("**/api/model-profiles/one", lambda r: r.fulfill(status=500, json={"detail": "磁碟滿了"}))
    group(page, "回答方式").get_by_role("button", name="更多").click()
    box = page.get_by_label("支援調整溫度")
    box.select_option("no")
    toast(page, "操作失敗：磁碟滿了")
    expect(box).to_have_value("auto")


def at(page, where: str) -> None:
    """The address, and the page that has heard of it."""
    page.evaluate("import('/static/console/store.js').then(({ store }) => { window.its = store; })")
    page.wait_for_function("(where) => location.hash === `#${where}` && [its.page, its.part, its.item].filter(Boolean).join('/') === where", arg=where)


NO_LIST = "Object.defineProperty(window, 'navigation', { value: undefined })"  # an older browser does not tell where in the history it is


@pytest.mark.parametrize("old", [False, True])
def test_a_page_that_was_refused_is_not_asked_about_again(server, open_page, old) -> None:
    """The address was put back as a new entry, so that going back led to the page that had just been refused (C-89)."""
    page = open_page(server, "settings/language", first=lambda p: old and p.add_init_script(NO_LIST))
    page.route("**/api/billing/**", lambda r: r.fulfill(json={"ok": True, "items": {}}))
    expect(page.get_by_role("heading", name="語言與地區", exact=True)).to_be_visible()
    for where in ("settings/look", "settings/model/qwen", "settings/about"):
        page.evaluate("(where) => { location.hash = where; }", where)
        at(page, where)
    page.go_back()
    at(page, "settings/model/qwen")
    page.get_by_role("button", name="新增模型").click()
    name, question = page.get_by_role("dialog", name="新增模型").get_by_label("名稱"), page.get_by_role("dialog", name="有未儲存的變更")
    name.fill("打到一半")

    def refuse() -> None:
        question.get_by_role("button", name="取消").click()
        at(page, "settings/model/qwen")
        expect(question).to_have_count(0)
        expect(name).to_have_value("打到一半")

    page.go_forward()
    refuse()
    page.evaluate("location.hash = '#settings/voice'")
    refuse()
    for _ in range(2 if old else 0):  # a step in which nothing happens, in the place of each refused page
        page.go_back()
        a_moment(page)
        expect(question).to_have_count(0)
    page.go_back()
    expect(question).to_be_visible()
    assert page.url.endswith("#settings/look")
    refuse()
    page.go_back()
    question.get_by_role("button", name="捨棄變更").click()
    at(page, "settings/language" if old else "settings/look")  # without the list, the refused page is gone from it
    expect(page.get_by_role("heading", name="語言與地區" if old else "外觀", exact=True)).to_be_visible()
    expect(page.get_by_role("dialog")).to_have_count(0)


def test_a_page_that_was_refused_is_left_after_a_long_day_as_well(server, open_page) -> None:
    """The browser keeps 50 entries and drops the oldest one, which changes the number of all the others (C-89)."""
    page = open_page(server, "settings/language")
    page.route("**/api/billing/**", lambda r: r.fulfill(json={"ok": True, "items": {}}))
    expect(page.get_by_role("heading", name="語言與地區", exact=True)).to_be_visible()
    for n in range(56):
        where = ("settings/look", "settings/about")[n % 2]
        page.evaluate("(where) => { location.hash = where; }", where)
        at(page, where)
    page.evaluate("location.hash = '#settings/model/qwen'")
    page.get_by_role("button", name="新增模型").click()
    new, question = page.get_by_role("dialog", name="新增模型"), page.get_by_role("dialog", name="有未儲存的變更")
    new.get_by_label("名稱").fill("打到一半")
    page.go_back()
    question.get_by_role("button", name="取消").click()
    at(page, "settings/model/qwen")
    page.evaluate("location.hash = '#settings/voice'")
    question.get_by_role("button", name="取消").click()
    at(page, "settings/model/qwen")
    expect(new.get_by_label("名稱")).to_have_value("打到一半")
    page.go_back()  # the page from before is still there
    expect(question).to_be_visible()
    at(page, "settings/about")


def test_a_new_model_is_kept_only_when_something_was_typed(server, open_page) -> None:
    """A dialog that had only been looked at asked when the page was closed, and did not close with a click beside it."""
    page = open_model(server, open_page, "qwen", allow=("status of 500",))
    new, asked = page.get_by_role("dialog", name="新增模型"), []
    page.on("dialog", lambda d: (asked.append(d.type), d.accept()))

    def opened():
        page.get_by_role("button", name="新增模型").click()
        new.get_by_role("button", name="OpenAI", exact=True).click()  # a service alone is no work that could be lost
        return new.get_by_label("名稱")

    opened()
    page.mouse.click(5, 5)
    expect(page.locator("dialog")).to_have_count(0)
    opened()
    page.goto(f"{server.url}/#chat")
    at(page, "chat")
    page.goto(f"{server.url}/#settings/model/qwen")
    expect(page.get_by_role("button", name="新增模型")).to_be_visible()
    expect(page.locator("dialog")).to_have_count(0)
    waiting = held(page, "model-profiles")
    opened()
    with page.expect_request("**/api/model-profiles"):
        new.get_by_role("button", name="建立").click()
    page.mouse.click(5, 5)  # while it is being made: it would not be said that it failed
    waiting[0].fulfill(status=500, json={"detail": "磁碟滿了"})
    expect(new.get_by_role("alert")).to_have_text("操作失敗：磁碟滿了")
    page.reload()
    assert asked == []
    name = opened()
    name.fill("one-word")
    page.mouse.click(5, 5)
    expect(name).to_have_value("one-word")
    page.reload()
    assert asked == ["beforeunload"]


@pytest.mark.parametrize("part, add, field", [("model/qwen", "新增模型", "API Key"), ("voices/qianwen", "新增聲線", "名稱")])
def test_escape_asks_before_what_is_typed_for_a_new_one_is_gone(server, open_page, part, add, field) -> None:
    page = open_model(server, open_page, "qwen")
    page.goto(f"{server.url}/#settings/{part}")
    new, question = page.get_by_role("dialog", name=add), page.get_by_role("dialog", name="有未儲存的變更")
    typed = new.get_by_label(field, exact=True)
    page.get_by_role("button", name=add).click()
    expect(new).to_be_visible()
    page.keyboard.press("Escape")  # nothing was typed: no question
    expect(page.locator("dialog")).to_have_count(0)  # it is hidden a moment before it is over
    page.get_by_role("button", name=add).click()
    typed.fill("打到一半")
    page.keyboard.press("Escape")
    expect(question).to_contain_text("關閉後，未儲存的變更將會遺失。")
    page.keyboard.press("Escape")  # of the question
    expect(page.locator("dialog")).to_have_count(1)
    expect(typed).to_have_value("打到一半")
    expect(typed).to_be_focused()
    if part == "model/qwen":  # a list above it closes alone
        page.route("**/api/models/discover", lambda r: r.fulfill(json={"ok": True, "models": []}))
        new.get_by_role("button", name="選擇").click()
        expect(page.get_by_role("dialog", name="選擇模型")).to_be_visible()
        page.keyboard.press("Escape")
        expect(page.locator("dialog")).to_have_count(1)
        expect(typed).to_have_value("打到一半")
    typed.press("End")
    page.keyboard.type("x")
    page.keyboard.press("Escape")
    question.get_by_role("button", name="取消").click()
    expect(page.locator("dialog")).to_have_count(1)
    expect(typed).to_have_value("打到一半x")
    page.keyboard.press("Escape")
    question.get_by_role("button", name="捨棄變更").click()
    expect(page.locator("dialog")).to_have_count(0)
    page.get_by_role("button", name=add).click()
    expect(typed).to_have_value("")
    typed.fill("打到一半")
    for _ in range(8):  # after some times in a row the browser closes it without being stopped. No question is left over then
        page.keyboard.press("Escape")
        a_moment(page)
        if not new.count():
            break
    expect(page.locator("dialog")).to_have_count(0)
    page.get_by_role("button", name=add).click()
    typed.fill("打到一半")
    new.get_by_role("button", name="取消").click()  # whoever says so is not asked
    expect(page.locator("dialog")).to_have_count(0)


@pytest.mark.parametrize("part, add, field", [("model/qwen", "新增模型", "API Key"), ("voices/qianwen", "新增聲線", "名稱")])
def test_what_is_typed_for_a_new_one_is_not_lost_without_a_word(server, open_page, part, add, field) -> None:
    """The button of the browser or of a phone took the dialog away, with everything in it (C-89)."""
    page = open_model(server, open_page, "qwen")
    page.goto(f"{server.url}/#settings/{part.replace('qianwen', 'gemini').replace('qwen', 'gemini')}")
    page.goto(f"{server.url}/#settings/look")
    page.goto(f"{server.url}/#settings/{part}")
    new = page.get_by_role("dialog", name=add)
    question = page.get_by_role("dialog", name="有未儲存的變更")
    page.get_by_role("button", name=add).click()
    page.go_back()  # nothing was typed: no question
    expect(page.get_by_role("heading", name="外觀", exact=True)).to_be_visible()
    expect(page.get_by_role("dialog")).to_have_count(0)

    page.go_forward()
    page.get_by_role("button", name=add).click()
    new.get_by_label(field, exact=True).fill("打到一半")
    page.go_back()
    question.get_by_role("button", name="取消").click()
    expect(question).to_have_count(0)
    expect(new.get_by_label(field, exact=True)).to_have_value("打到一半")
    expect(page).to_have_url(f"{server.url}/#settings/{part}")

    page.goto(f"{server.url}/#chat")  # from here it comes back with the page
    expect(page.get_by_role("dialog")).to_have_count(0)
    page.goto(f"{server.url}/#settings/language")  # but not when another part is opened
    expect(question).to_be_visible()
    page.keyboard.press("Escape")
    expect(question).to_have_count(0)
    expect(new.get_by_label(field, exact=True)).to_have_value("打到一半")
    expect(page).to_have_url(f"{server.url}/#settings/{part}")

    page.go_back()  # to the conversation: the refused page is not on the way
    at(page, "chat")
    page.go_forward()
    at(page, f"settings/{part}")
    page.goto(f"{server.url}/#settings/about")
    expect(question).to_be_visible()
    page.go_back()  # an answer as well
    at(page, f"settings/{part}")
    expect(question).to_have_count(0)
    expect(new.get_by_label(field, exact=True)).to_have_value("打到一半")
    page.goto(f"{server.url}/#settings/about")
    expect(question).to_be_visible()
    page.goto(f"{server.url}/#chat")  # while the question is open: to the conversation, and nothing is lost there
    at(page, "chat")
    expect(page.get_by_placeholder("輸入訊息")).to_be_visible()
    expect(page.get_by_role("dialog")).to_have_count(0)
    a_moment(page)
    assert page.url.endswith("#chat")
    page.goto(f"{server.url}/#settings/{part}")
    expect(new.get_by_label(field, exact=True)).to_have_value("打到一半")

    page.evaluate("location.hash = '#settings/language'")
    question.get_by_role("button", name="捨棄變更").click()
    expect(page.get_by_role("heading", name="語言與地區", exact=True)).to_be_visible()
    expect(page.get_by_role("dialog")).to_have_count(0)
    page.goto(f"{server.url}/#settings/{part}")
    expect(page.get_by_role("button", name=add)).to_be_visible()
    expect(page.get_by_role("dialog")).to_have_count(0)


@pytest.mark.parametrize("part, add, field", [("model", "新增模型", "名稱"), ("voices", "新增聲線", "ID（選填）")])
def test_one_word_for_a_new_one_is_enough_to_ask(server, open_page, part, add, field) -> None:
    other = {"model": ("qwen", "gemini"), "voices": ("qianwen", "gemini")}[part]
    page = open_page(server, f"settings/{part}/{other[0]}")
    new, question = page.get_by_role("dialog", name=add), page.get_by_role("dialog", name="有未儲存的變更")
    page.get_by_role("button", name=add).click()
    if part == "model":  # a service alone is no work that could be lost
        new.get_by_role("button", name="OpenAI", exact=True).click()
        page.evaluate("location.hash = '#settings/look'")
        expect(page.get_by_role("heading", name="外觀", exact=True)).to_be_visible()
        expect(page.get_by_role("dialog")).to_have_count(0)
        page.goto(f"{server.url}/#settings/{part}/{other[0]}")
        page.get_by_role("button", name=add).click()
    typed = new.get_by_label(field)
    typed.fill("one-word")
    page.evaluate(f"location.hash = '#settings/{part}/{other[1]}'")  # the same part, where it stays
    at(page, f"settings/{part}/{other[1]}")
    a_moment(page)
    expect(question).to_have_count(0)
    page.evaluate("location.hash = '#settings/look'")
    question.get_by_role("button", name="取消").click()
    expect(page).to_have_url(f"{server.url}/#settings/{part}/{other[1]}")
    expect(typed).to_have_value("one-word")


def test_leaving_the_own_voice_service_really_clears_it(server, open_page) -> None:
    server.api("/api/model-profiles", {"id": "a", "name": "A", "voice_pipeline": "openai_audio", "voice_base_url": "http://host-a:1/v1", "voice_api_key": "k1", "voice_tts_base_url": "http://host-b:1/v1", "voice_tts_api_key": "k2", "asr_model": "m"})
    page = open_model(server, open_page, "a")
    voice = group(page, "語音服務")
    voice.get_by_role("combobox", name="服務類型").select_option("vllm_omni")  # the boxes are empty now, but something is stored
    voice.get_by_role("radio", name="使用共用服務").click()
    answer(page, "取消", says="將會遺失")
    voice.get_by_role("radio", name="使用共用服務").click()
    answer(page, "繼續", says="將會遺失")
    expect(page.locator(".savebar")).to_be_hidden()
    expect(voice.get_by_role("radio", name="使用共用服務")).to_have_attribute("aria-checked", "true")
    now = model(server, "a")
    assert not any(now[k] for k in ("voice_base_url", "voice_api_key_set", "voice_tts_base_url", "voice_tts_api_key_set", "asr_model"))


def test_a_self_hosted_key_is_not_taken_for_one_of_openai(server, open_page) -> None:
    server.api("/api/model-profiles", {"id": "v", "name": "V", "voice_pipeline": "vllm_omni"})
    page = open_model(server, open_page, "v")
    asked: list[dict] = []
    page.route("**/api/model-profiles/v/models", lambda r: (asked.append(r.request.post_data_json), r.fulfill(json={"ok": True, "models": []})))
    voice = group(page, "語音服務")
    voice.get_by_label("辨識 API Key（選填）").fill("sk-my-own")
    voice.get_by_label("合成伺服器網址").fill("https://api.openai.com/v1")
    voice.get_by_role("button", name="選擇").last.click()
    expect(page.get_by_role("dialog")).to_be_visible()
    assert [(a["base_url"], a["api_key"]) for a in asked] == [("https://api.openai.com/v1", "")]


def test_only_numbers_that_are_shown_can_stop_saving(server, open_page) -> None:
    server.api("/api/model-profiles", {"id": "ds", "name": "DeepSeek"})
    page = open_model(server, open_page, "ds")
    group(page, "回答方式").get_by_role("button", name="更多").click()
    page.get_by_role("spinbutton", name="溫度").fill("")
    page.get_by_label("保留對話輪數").fill("")
    choice(page, "服務").select_option("gemini")
    save(page)
    toast(page, "請輸入數值")
    page.get_by_label("保留對話輪數").fill("9")
    save(page)
    expect(page.locator(".savebar")).to_be_hidden()
    now = model(server, "ds")
    assert (now["llm_provider"], now["llm_context_turns"], now["llm_temperature"]) == ("gemini", 9, 0.75)


def test_a_late_question_does_not_open_over_another_model(server, open_page) -> None:
    server.api("/api/model-profiles", {"id": "ds", "name": "DeepSeek"})
    server.api("/api/profiles/qianwen", {"model_profile_id": "ds"})
    page = open_model(server, open_page, "ds")
    waiting = held(page, "voice-service/switch-impact*")
    voice, sent = group(page, "語音服務"), requests_of(page)
    voice.get_by_role("radio", name="獨立設定").click()
    voice.get_by_role("combobox", name="服務類型").select_option("openai_audio")
    with page.expect_request("**/api/voice-service/switch-impact*"):
        save(page)
    page.goto(f"{server.url}/#settings/model/qwen")
    answered(page, waiting[0])
    a_moment(page)
    expect(page.get_by_role("dialog")).to_have_count(0)
    assert sent == []
    page.goto(f"{server.url}/#settings/model/ds")
    expect(voice.get_by_role("combobox", name="服務類型")).to_have_value("openai_audio")  # still there, still unsaved
    expect(page.locator(".savebar")).to_be_visible()


def test_removing_a_key_also_empties_the_box_and_the_same_text_from_elsewhere_counts_as_saved(server, open_page) -> None:
    server.api("/api/model-profiles", {"id": "ds", "name": "DeepSeek", "llm_model": "ds-m", "llm_api_key": "old"})
    page = open_model(server, open_page, "ds")
    page.get_by_label("API Key", exact=True).fill("half")
    page.get_by_label("名稱", exact=True).fill("新名字")
    group(page, "連線").get_by_role("button", name="清除").click()
    answer(page, "清除")
    expect(page.get_by_label("API Key", exact=True)).to_have_value("")
    expect(page.get_by_label("名稱", exact=True)).to_have_value("新名字")
    expect(page.locator(".savebar")).to_be_visible()
    server.api("/api/model-profiles/ds", {"name": "新名字"})  # another window saves the same
    expect(page.locator(".savebar")).to_be_hidden()
    expect(page.locator(".side .dot")).to_have_count(0)


@pytest.mark.parametrize("size", SIZES)
def test_many_models_fit(server, open_page, size) -> None:
    for i in range(12):
        server.api("/api/model-profiles", {"id": f"m{i}", "name": f"一個名字很長很長的模型設定檔{i}號"[:24], "llm_preset": "openrouter", "llm_model": f"some-company/a-very-long-model-name-that-never-ends-instruct-2026-{i}", "voice_pipeline": "vllm_omni" if i % 2 else "shared_omlx"})
    for i in range(12):
        server.api("/api/profiles", {"id": f"c{i}", "name": f"很長的角色名字{i}", "model_profile_id": "m11", "voice_profile_id": "qianwen"})
    page = open_model(server, open_page, "m11", size)
    expect(page.locator(".used-by")).to_contain_text("12 個角色使用中")
    expect(page.get_by_text("無法刪除使用中的模型（12 個角色）")).to_be_visible()
    expect(page.locator(".list-rows .pick[aria-current]")).to_be_in_viewport()
    page.get_by_label("名稱", exact=True).fill("改")
    too_wide = page.evaluate("() => [...document.querySelectorAll('.main *, .side > *')].filter((e) => { const r = e.getBoundingClientRect(); return r.width && (r.right > innerWidth + 1 || r.left < -1); }).map((e) => `${e.tagName}.${e.className}`).slice(0, 5)")
    assert too_wide == []
    over = page.evaluate("() => [...document.querySelectorAll('.main .rows *, .main .head *')].filter((e) => { const r = e.getBoundingClientRect(), a = e.closest('.rows, .head').getBoundingClientRect(); return r.width && (r.right > a.right + 1 || r.left < a.left - 1); }).map((e) => `${e.tagName}.${e.className}`).slice(0, 5)")
    assert over == []
    expect(page.locator(".savebar")).to_be_in_viewport()
    if size == "phone":
        page.get_by_role("button", name="全部對話模型").click()
        find = page.get_by_role("dialog").get_by_role("searchbox")
    else:
        find = page.locator(".side-find input")
    rows = page.locator(".everyone a.pick" if size == "phone" else ".list-rows a.pick")
    for words, count in (("2026-7", 1), ("角色名字3", 1), ("oMLX", 1)):  # the model, who uses it, and the service
        find.fill(words)
        expect(rows).to_have_count(count)


def test_c20_unset_model_badges_key_validation_and_missing_from_list_warning(server, open_page, ai) -> None:
    """C-20 #1 & #2: blank cloud create, key-without-model blocked in modal, 還沒選模型 badges on list/model/character, and missing-from-list banner in ModelPick."""
    page = open_model(server, open_page, "qwen")

    # 1) Create modal: cloud service starts blank; key without model is blocked with 請先選模型; empty key succeeds
    page.get_by_role("button", name="新增模型").click()
    box = page.get_by_role("dialog").first
    box.get_by_role("button", name="OpenAI", exact=True).click()
    expect(box.locator("#m-new-model")).to_have_value("")
    box.get_by_label("API Key").fill("sk-no-model")
    box.get_by_role("button", name="建立").click()
    expect(box.get_by_role("alert")).to_have_text("請先選擇模型")
    box.get_by_label("API Key").fill("")
    box.get_by_label("ID（選填）").fill("oai_new")
    box.get_by_role("button", name="建立").click()
    toast(page, "已建立「OpenAI」")

    # 2) Unselected model badge appears in SideList, on the model page, AND on the character page
    expect(page.locator(".side .pick[aria-current]")).to_contain_text("尚未選擇模型")
    expect(group(page, "連線")).to_contain_text("尚未選擇模型")
    expect(group(page, "連線").get_by_role("button", name="選擇")).to_be_visible()

    server.api("/api/profiles/qianwen", {"model_profile_id": "oai_new"})
    page.goto(f"{server.url}/#character/qianwen")
    expect(group(page, "使用設定")).to_contain_text("「OpenAI」尚未選擇模型")

    # 3) ModelPick warns when the currently configured model is no longer in the provider's returned list
    server.api("/api/model-profiles", {"id": "old_m", "name": "OldModel", "llm_preset": "custom", "llm_base_url": ai.url, "llm_model": "retired-model-2024"})
    page.goto(f"{server.url}/#settings/model/old_m")
    group(page, "連線").get_by_role("button", name="選擇").click()
    dlg = page.get_by_role("dialog")
    expect(dlg.get_by_role("status")).to_have_text("清單中找不到 retired-model-2024，此模型可能已停用")
    dlg.get_by_role("button", name="a-model").click()
    expect(page.get_by_label("模型", exact=True)).to_have_value("a-model")
    save(page)
    expect(page.locator(".savebar")).to_be_hidden()

    # After picking a model in the list, the warning disappears
    group(page, "連線").get_by_role("button", name="選擇").click()
    expect(page.get_by_role("dialog").get_by_role("button", name="a-model")).to_be_visible()
    expect(page.get_by_role("dialog").get_by_role("status")).to_have_count(0)
    page.get_by_role("dialog").get_by_role("button", name="關閉").click()

    # The same model written in another way: Ollama leaves out ":latest", Google takes "models/…" as well
    for written in ("models/a-model", "A-model:latest"):
        server.api("/api/model-profiles/old_m", {"llm_model": written})
        page.reload()
        group(page, "連線").get_by_role("button", name="選擇").click()
        expect(page.get_by_role("dialog").get_by_role("button", name="a-model")).to_be_visible()
        expect(page.get_by_role("dialog").get_by_role("status")).to_have_count(0)
        page.get_by_role("dialog").get_by_role("button", name="關閉").click()

    # oMLX without a name uses the shared one, so nothing is missing
    server.api("/api/model-profiles", {"id": "mac2", "name": "Mac2", "llm_provider": "omlx"})
    page.goto(f"{server.url}/#settings/model/mac2")
    expect(page.locator(".main h2")).to_contain_text("Mac2")
    expect(group(page, "連線")).not_to_contain_text("尚未選擇模型")
    expect(page.locator(".side .pick[aria-current]")).not_to_contain_text("尚未選擇模型")

    # 4) C-20 #4: Gemini Live model uses ModelPick (category=gemini_live) instead of hardcoded LIVE_MODELS
    server.api("/api/model-profiles", {"id": "gem_live_m", "name": "GemLive", "llm_provider": "gemini", "voice_pipeline": "gemini_live"})
    page.goto(f"{server.url}/#settings/model/gem_live_m")
    voice_box = group(page, "語音服務")
    expect(voice_box).to_contain_text("尚未選擇模型")
    live_reqs: list[dict] = []
    page.route(
        "**/api/model-profiles/gem_live_m/models",
        lambda r: (
            live_reqs.append(r.request.post_data_json),
            r.fulfill(json={"ok": True, "models": [{"id": "gemini-live-from-list", "label": "Gemini Live", "category": "gemini_live"}]}),
        ),
    )
    voice_box.get_by_role("button", name="選擇").click()
    page.get_by_role("dialog").get_by_role("button", name="gemini-live-from-list").click()
    assert live_reqs == [{"target": "llm", "provider": "gemini", "category": "gemini_live", "api_key": ""}]
    expect(voice_box.get_by_label("Gemini Live 模型")).to_have_value("gemini-live-from-list")
    save(page)
    expect(page.locator(".savebar")).to_be_hidden()
    assert model(server, "gem_live_m")["gemini_live_model"] == "gemini-live-from-list"


def test_c20_fresh_install_first_chat_shows_where_to_pick_model(server, open_page) -> None:
    """C-20 fresh install: pages work with nothing chosen, and the first chat message tells the user where to pick a model."""
    page = open_page(server, "chat")
    # Fresh built-in Gemini model has no llm_model chosen yet; switch to 哈基米 and send first message
    page.locator(".list .pick", has_text="哈基米").click()
    box = page.get_by_label("輸入訊息")
    box.fill("早安")
    box.press("Enter")
    toast(page, "「Gemini」尚未選擇模型，請前往「設定 → 對話模型」選擇")
    # Navigating to settings/model, character, and memory works cleanly without errors
    page.goto(f"{server.url}/#settings/model/gemini")
    expect(group(page, "連線")).to_contain_text("尚未選擇模型")
    page.goto(f"{server.url}/#character/gemini")
    expect(group(page, "使用設定")).to_contain_text("「Gemini」尚未選擇模型")


# ---- the key of oMLX (C-64) ----


def pick_a_model(page, box) -> None:
    box.get_by_role("button", name="選擇").first.click()
    page.get_by_role("dialog").last.get_by_role("button", name="a-model").click()


def test_an_omlx_with_an_address_of_its_own_has_a_key(server, open_page, computers) -> None:
    (mac, got), _ = computers
    server.api("/api/model-profiles", {"id": "mac", "name": "Mac", "llm_provider": "omlx"})
    page = open_model(server, open_page, "mac")
    address, key = page.get_by_label("網址", exact=True), page.get_by_label("API Key", exact=True)
    expect(address).to_have_value("")
    expect(key).to_have_count(0)  # the shared one, with the shared key
    address.fill(mac)
    expect(key).to_have_attribute("placeholder", "選填")
    key.fill("mac-key")
    address.fill("")
    expect(key).to_have_count(0)
    expect(page.locator(".savebar")).to_be_hidden()  # nothing is left that cannot be seen
    address.fill(mac)
    expect(key).to_have_value("")
    key.fill("mac-key")
    pick_a_model(page, group(page, "連線"))
    assert got == ["Bearer mac-key"]
    save(page)
    expect(key).to_have_attribute("placeholder", "已儲存")
    page.get_by_role("button", name="測試連線").click()
    expect(page.locator(".note.good")).to_be_visible()
    assert set(got) == {"Bearer mac-key"} and len(got) > 1


def test_a_new_omlx_can_have_a_key(server, open_page, computers) -> None:
    (mac, got), _ = computers
    page = open_model(server, open_page, "qwen")
    page.get_by_role("button", name="新增模型").click()
    box = page.get_by_role("dialog").first
    box.get_by_role("button", name="oMLX", exact=True).click()
    expect(box.get_by_label("API Key")).to_have_count(0)
    box.get_by_label("網址").fill(mac)
    box.get_by_label("API Key").fill("mac-key")
    pick_a_model(page, box)
    box.get_by_label("ID（選填）").fill("mac")
    box.get_by_role("button", name="建立").click()
    toast(page, "已建立「oMLX」")
    assert got == ["Bearer mac-key"] and model(server, "mac")["llm_api_key_set"]


@pytest.mark.parametrize("which", ["共用語音服務", "備用語音服務"])
def test_the_key_of_an_omlx_for_voices(server, open_page, computers, which: str) -> None:
    (mac, got), (other, others) = computers
    server.api("/api/config", {"omlx_base_url": other, "omlx_api_key": "of the shared one", "backup_voice_provider": "omlx"})
    page = open_page(server, "settings/voice")
    card = page.locator("section.group").filter(has=page.get_by_role("heading", name=which))
    address, key = card.get_by_label("oMLX 網址"), card.get_by_label("API Key（選填）")
    address.fill(mac)
    key.fill("mac-key")
    pick_a_model(page, card)
    assert got == ["Bearer mac-key"] and others == []
    card.get_by_role("button", name="儲存").click()
    expect(key).to_have_attribute("placeholder", "已儲存")
    expect(key).to_have_value("")
    pick_a_model(page, card)  # the stored one
    assert got == ["Bearer mac-key"] * 2
    address.fill(f"{other}/")  # only for the address it was stored with
    pick_a_model(page, card)
    assert len(got) == 2 and "Bearer mac-key" not in others
    address.fill(mac)
    card.get_by_role("button", name="清除").click()
    expect(key).to_have_attribute("placeholder", "本機可留空")
    saved = server.api("/api/config")
    assert not saved["omlx_api_key_set" if which.startswith("共用") else "backup_voice_asr_api_key_set"]


# ---- a key that was typed (C-66) ----

AGAIN = re.compile("^網址已變更，請重新輸入")


def move(page, address, url: str) -> None:
    """As somebody does it: by typing, and then going on to the next field."""
    address.fill("")
    address.press_sequentially(url)
    address.press("Tab")


def test_a_typed_key_of_a_new_model_does_not_go_along_to_another_address(server, open_page, computers) -> None:
    (first, got), (second, others) = computers
    page = open_model(server, open_page, "qwen")
    page.get_by_role("button", name="新增模型").click()
    box = page.get_by_role("dialog").first
    box.get_by_role("button", name="其他 OpenAI 相容服務", exact=True).click()
    address, key = box.get_by_label("網址"), box.get_by_label("API Key")
    key.fill("first-key")
    move(page, address, first)
    expect(key).to_have_value("first-key")  # there was no address yet
    move(page, address, f"{first}/")
    expect(key).to_have_value("first-key")  # the same computer
    pick_a_model(page, box)
    assert got == ["Bearer first-key"]
    address.fill(second)
    pick_a_model(page, box)
    assert others == [None]
    expect(key).to_have_value("")
    expect(key).to_have_attribute("placeholder", AGAIN)
    key.fill("second-key")
    pick_a_model(page, box)
    assert others == [None, "Bearer second-key"] and got == ["Bearer first-key"]


def test_a_typed_key_of_a_model_does_not_go_along_to_another_address(server, open_page, computers) -> None:
    (first, got), (second, others) = computers
    server.api("/api/model-profiles", {"id": "mine", "name": "Mine", "llm_provider": "openai_compat", "llm_preset": "custom", "llm_base_url": first, "llm_api_key": "stored", "llm_model": "a-model"})
    page = open_model(server, open_page, "mine")
    address, key = page.get_by_label("網址", exact=True), page.get_by_label("API Key", exact=True)
    key.fill("typed")
    address.fill(second)
    pick_a_model(page, group(page, "連線"))
    assert others == [None]
    expect(key).to_have_attribute("placeholder", AGAIN)
    move(page, address, first)
    expect(key).to_have_attribute("placeholder", "已儲存")  # the stored one belongs there
    pick_a_model(page, group(page, "連線"))
    assert got == ["Bearer stored"]


def test_a_typed_key_of_an_own_voice_does_not_go_along_to_another_address(server, open_page, computers) -> None:
    (first, got), (second, others) = computers
    server.api("/api/model-profiles", {"id": "mine", "name": "Mine", "llm_provider": "openai_compat", "llm_preset": "custom", "llm_base_url": first, "llm_model": "a-model", "voice_pipeline": "vllm_omni", "voice_base_url": first})
    page = open_model(server, open_page, "mine")
    box = group(page, "語音服務")
    hearing, speaking = box.get_by_label("辨識 API Key（選填）"), box.get_by_label("合成 API Key（選填）")
    hearing.fill("to-hear")
    speaking.fill("to-speak")
    box.get_by_label("辨識伺服器網址").fill(second)
    for button in (0, 1):  # one to hear, one to speak
        box.get_by_role("button", name="選擇").nth(button).click()
        page.get_by_role("dialog").get_by_role("button", name="a-model").click()
    assert others == [None, None] and got == []
    expect(hearing).to_have_attribute("placeholder", AGAIN)
    expect(speaking).to_have_attribute("placeholder", AGAIN)


@pytest.mark.parametrize("which", ["共用語音服務", "備用語音服務"])
def test_a_typed_key_of_a_voice_service_does_not_go_along_to_another_address(server, open_page, computers, which: str) -> None:
    (first, got), (second, others) = computers
    part = "shared" if which.startswith("共用") else "backup"
    server.api("/api/config", {"shared_voice_provider": "vllm_omni", "backup_voice_provider": "vllm_omni"})
    page = open_page(server, "settings/voice")
    card = page.locator("section.group").filter(has=page.get_by_role("heading", name=which))
    address, key = card.get_by_label("辨識伺服器網址"), card.get_by_label("辨識 API Key（選填）")
    key.fill("typed")
    card.get_by_role("button", name="儲存").click()
    toast(page, "請先輸入網址")  # a key without an address is not kept
    expect(key).to_have_value("typed")
    move(page, address, first)
    pick_a_model(page, card)
    assert got == ["Bearer typed"]
    address.fill(second)
    pick_a_model(page, card)
    assert others == [None]
    expect(key).to_have_attribute("placeholder", AGAIN)
    key.fill("again")
    sent: list[dict] = []
    page.on("request", lambda r: sent.append(r.post_data_json) if r.url.endswith("/api/config") and r.method == "POST" else None)
    card.get_by_label(re.compile("服務類型")).select_option("none")
    card.get_by_role("button", name="儲存").click()
    toast(page, "已儲存")
    assert sent and not [field for field in sent[0] if field.endswith("_key")]  # what is not on the page is not sent
    assert not server.api("/api/config")[f"{part}_voice_asr_api_key_set"]


def test_a_typed_key_of_the_backup_does_not_go_to_the_shared_mac(server, open_page, computers) -> None:
    (mac, got), (other, others) = computers
    server.api("/api/config", {"omlx_base_url": mac, "omlx_api_key": "main", "backup_voice_provider": "omlx"})
    page = open_page(server, "settings/voice")
    card = page.locator("section.group").filter(has=page.get_by_role("heading", name="備用語音服務"))
    card.get_by_label("oMLX 網址").fill(other)
    card.get_by_label("API Key（選填）").fill("spare")
    card.get_by_label("oMLX 網址").fill("")
    pick_a_model(page, card)
    assert "Bearer spare" not in got and others == []


def test_a_key_of_an_own_omlx_for_voices_needs_an_address(server, open_page, computers) -> None:
    """Without one it is the shared oMLX, and that one has its own key (C-69)."""
    (mac, got), (other, others) = computers
    server.api("/api/config", {"omlx_base_url": mac, "omlx_api_key": "main"})
    server.api("/api/model-profiles", {"id": "mine", "name": "Mine", "llm_provider": "omlx", "llm_model": "a-model", "voice_pipeline": "custom_omlx"})
    page = open_model(server, open_page, "mine")
    box = group(page, "語音服務")
    key = box.get_by_label("API Key（選填）")
    key.fill("private")
    save(page)
    toast(page, "請先輸入網址")
    expect(key).to_have_value("private")
    box.get_by_label("oMLX 網址").fill(other)
    save(page)
    expect(key).to_have_attribute("placeholder", "已儲存")
    server.api("/api/config", {"omlx_base_url": f"{mac}/"})
    box.get_by_role("button", name="選擇").first.click()
    page.get_by_role("dialog").last.get_by_role("button", name="a-model").click()
    assert others == ["Bearer private"] and "Bearer private" not in got


def test_the_hint_about_a_lost_key_goes_away_when_the_address_is_saved(server, open_page, computers) -> None:
    (first, _), (second, _) = computers
    server.api("/api/config", {"shared_voice_provider": "vllm_omni", "shared_voice_asr_base_url": first, "shared_voice_asr_api_key": "stored"})
    page = open_page(server, "settings/voice")
    card = page.locator("section.group").filter(has=page.get_by_role("heading", name="共用語音服務"))
    address, key = card.get_by_label("辨識伺服器網址"), card.get_by_label("辨識 API Key（選填）")
    move(page, address, second)
    expect(key).to_have_attribute("placeholder", AGAIN)
    expect(card.get_by_role("button", name="清除")).to_have_count(0)
    move(page, address, first)
    expect(key).to_have_attribute("placeholder", "已儲存")
    key.fill("typed")
    address.fill(second)
    card.get_by_role("button", name="儲存").click()
    toast(page, "已儲存")
    expect(key).to_have_attribute("placeholder", "本機可留空")
    assert not server.api("/api/config")["shared_voice_asr_api_key_set"]
